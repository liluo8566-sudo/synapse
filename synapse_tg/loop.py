"""Async Telegram message loop: inbound text → provider → split → reply."""

from __future__ import annotations

import asyncio
import collections
import json
import logging
import os
import queue
import re
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple

from telegram import Bot, Message, MessageEntity, MessageOriginUser, ReactionTypeEmoji, Update
from telegram.constants import ChatAction
from telegram.error import BadRequest, NetworkError, RetryAfter, TimedOut
from telegram.ext import ContextTypes

from synapse_core import bridge_state_store, heartbeat, last_active
from synapse_core.qidu_notebook import NotebookSync
from synapse_core.qidu_signal import QiduSignalPoller
from synapse_core.marrow_session import get_session_created_at, get_session_effort, regen_suppress_path
from synapse_core.commands import messages
from synapse_core.commands.registry import CommandContext, Registry
from synapse_core.debounce import InboundBuffer
from synapse_core.providers.cc import ClaudeCodeProvider, BRIDGE_DELIVERY_PROMPT, MEDIA_SYSTEM_PROMPT, NIGHT_SYSTEM_PROMPT, POLL_EOF, QUOTE_SYSTEM_PROMPT, SILENCE_SYSTEM_PROMPT, is_turn_event
from synapse_core.providers.codex import CodexProvider, is_codex_model
from synapse_core.providers.errors import ProviderDeadError
from synapse_core.state import BridgeState, remember_resolved_model
from synapse_core.text_clean import strip_tool_xml
from synapse_core.translate import default_translate_cmd, needs_translation, translate
from synapse_core.usage import save_snapshot_from_rate_limit_event

from .media.inbound import (
    build_read_instruction,
    download_tg_file,
    materialize_animation,
    materialize_document,
    materialize_photo,
    materialize_sticker,
    materialize_video,
)
from .markdown import gfm_to_tg_html
from .media.outbound import send_media
from . import bark as _bark
from . import effects
from .outbox import Outbox
from . import reactions
from . import voice_ledger
from .shell import _tzinfo
from .split import pack_for_tg, split_for_tg_typed
from . import tts as _tts
from .stt import transcribe, voice_line
from .typing_action import TypingAction

if TYPE_CHECKING:
    from .config import TgConfig

logger = logging.getLogger(__name__)

_SEND_GAP_SEC = 0.05
_AUTONOMOUS_DRAIN_TIMEOUT = 120
_MAX_CONSECUTIVE_DEATHS = 3
_FLUSH_INTERVAL_SEC = 0.5
# Extra seconds added on top of a 429 RetryAfter before retrying the send.
_RETRY_AFTER_MARGIN_SEC = 0.5
# Outbox drain: an item queued less than this long before the drain started
# is "immediate" (the usual case — enqueued and sent in the same call), not
# "late" — avoids an "outbox drained ... delivered late" log on every normal
# reply just because drain_started_at is read a few microseconds after
# queued_at.
_OUTBOX_LATE_SEC = 5.0
# _deliver_reply's trigger_msg_id sentinel: this flush's batch had no new
# user message (e.g. only a reaction event) — a bare <react> has no default
# target. Distinct from trigger_msg_id=None (caller didn't specify one;
# falls back to the live _last_private_msg_id).
NO_DEFAULT_REACT_TARGET = object()
# Idle listener scheduling (internal, not user-varying): poll one line each
# iteration; after releasing the lock, yield long enough for a pending
# check_flush to win it (asyncio.Lock wakes waiters FIFO; the sleep guarantees
# a window).
_LISTEN_POLL_TIMEOUT_SEC = 1.0
_LISTEN_RELEASE_SLEEP_SEC = 0.25

# Marker the recv-drain thread puts after each turn's result so the async
# consumer can tell turn boundaries apart across multiple back-to-back turns.
_TURN_END = object()

# Prepended once to the next flushed private body after part of the previous
# reply was queued by the outbox (see TgLoop._outbox_note_chats) — tells the
# model why the user may be seeing a late/duplicate-looking bubble.
_OUTBOX_MODEL_NOTE = (
    "[bridge: part of your previous reply did not reach the user because of "
    "a network failure. The bridge queued it and delivers it automatically "
    "once the connection recovers, so it may arrive late. Do not repeat it.]"
)


class SendOutcome(NamedTuple):
    """Result of sending one bubble (text, voice-as-text, or via
    _send_text_bubble's retry/fallback). `message` is the sent Message on
    success. `transient=True` marks a network blip (NetworkError/TimedOut)
    or a RetryAfter the in-line retry gave up on — the outbox should queue
    the rest of the turn and retry later; `retry_after` then carries the
    RetryAfter hint (seconds) for the outbox's backoff. Media and
    TTS-synthesized voice sends never report transient (send_media's
    failure modes are unchanged, out of scope) — a None message there is
    always permanent, same as before this feature."""

    message: Message | None
    transient: bool = False
    retry_after: float | None = None


def _is_unsolicited_first_event(ev: dict) -> bool:
    """A turn whose FIRST event is system/task_notification is unsolicited:
    the CLI ran a NEW turn with no stdin (background task completion)."""
    return ev.get("type") == "system" and ev.get("subtype") == "task_notification"


def _think_html(prefix: str, text: str) -> str:
    """Shared spoiler-blockquote wrapper for a thinking bubble, used by the
    initial send and the later in-place translation edit."""
    return f"<tg-spoiler><blockquote expandable>{prefix}{gfm_to_tg_html(text)}</blockquote></tg-spoiler>"


def _is_thinking_bubble(reply: Message, bot_id: int | None, thinking_ids: set[int]) -> bool:
    """True if `reply` is one of our thinking bubbles: its id was recorded as
    thinking, or this bot sent it with an expandable blockquote (only
    _think_html emits that; normal replies use a plain blockquote)."""
    if reply.message_id in thinking_ids:
        return True
    if bot_id is None or reply.from_user is None or reply.from_user.id != bot_id:
        return False
    return any(
        getattr(e, "type", None) == MessageEntity.EXPANDABLE_BLOCKQUOTE
        for e in getattr(reply, "entities", None) or ()
    )


class _NullTyping:
    """No-op typing sink for draining a turn with no chat target."""

    running = True

    def start(self) -> None:
        pass

    def stop(self) -> None:
        pass

# HTML-comment silence protocol lives in synapse_core.text_filters;
# re-exported here so existing imports keep working.
from synapse_core.text_filters import strip_html_comments  # noqa: E402


def _private_prefix(private_template: str) -> str:
    """Render the private-chat metadata prefix (no placeholders). A template
    with unknown placeholders falls back to the raw string. Shared by
    _chat_meta's private branch and the reaction event line."""
    try:
        return private_template.format()
    except (KeyError, ValueError):
        return private_template


def _chat_meta(msg, group_template: str = "[group:{title} from:{name}({uid})] ", private_template: str = "") -> str:
    """Return a metadata prefix driven by config templates.
    Group: renders group_template with {title}/{name}/{uid}.
    Private: returns private_template as-is (no placeholders).
    A template with unknown placeholders falls back to the raw string."""
    chat = msg.chat
    if chat.type in ("group", "supergroup"):
        user = msg.from_user
        name = user.first_name if user else "?"
        uid = user.id if user else "?"
        title = chat.title or str(chat.id)
        try:
            return group_template.format(title=title, name=name, uid=uid)
        except (KeyError, ValueError):
            return group_template
    return _private_prefix(private_template)


def _inbound_summary(msg) -> str:
    """Reaction-target summary for one inbound (her) private message, read
    straight off the raw telegram.Message — text as-is, media as a tag
    (reactions.inbound_media_summary) with any caption appended.

    Uses getattr throughout: a real telegram.Message always has every one
    of these attributes (None when absent), but lightweight test doubles
    elsewhere in the suite only stub the ones they exercise."""
    caption = (getattr(msg, "caption", None) or "").strip()
    if getattr(msg, "photo", None):
        return reactions.inbound_media_summary("photo", caption=caption)
    sticker = getattr(msg, "sticker", None)
    if sticker:
        return reactions.inbound_media_summary("sticker", emoji=getattr(sticker, "emoji", None) or "")
    if getattr(msg, "animation", None):
        return reactions.inbound_media_summary("gif", caption=caption)
    if getattr(msg, "video", None):
        return reactions.inbound_media_summary("video", caption=caption)
    if getattr(msg, "voice", None):
        return reactions.inbound_media_summary("voice", caption=caption)
    document = getattr(msg, "document", None)
    if document:
        return reactions.inbound_media_summary(
            "file", filename=getattr(document, "file_name", None) or "", caption=caption
        )
    return (getattr(msg, "text", None) or "").strip()


def _passes_mention_gate(
    msg,
    bot_username: str | None,
    bot_id: int | None,
    keywords: list[str],
    *,
    afterglow_sec: float = 0.0,
    last_outbound: "dict[int, float] | None" = None,
    forward_allow_ids: "list[int] | None" = None,
) -> bool:
    """Group mention gate: accept iff keyword hit, @botusername mention,
    reply to a bot message, within afterglow window, or forwarded from an
    allowed user. Returns True for private messages (gate N/A)."""
    chat = msg.chat
    if chat.type not in ("group", "supergroup"):
        return True
    text = msg.text or msg.caption or ""
    # (a) keyword hit (case-insensitive substring)
    lower = text.lower()
    for kw in keywords:
        if kw.lower() in lower:
            return True
    # (b) @botusername mention
    if bot_username and f"@{bot_username}".lower() in lower:
        return True
    # (c) reply to bot's own message
    reply = msg.reply_to_message
    if (
        reply is not None
        and reply.from_user is not None
        and bot_id is not None
        and reply.from_user.id == bot_id
    ):
        return True
    # (d) afterglow window: bot recently sent a message to this chat
    if (
        afterglow_sec > 0
        and last_outbound is not None
        and (time.monotonic() - last_outbound.get(chat.id, 0.0)) < afterglow_sec
    ):
        return True
    # (e) forwarded message from an allowed user id
    if (
        forward_allow_ids
        and getattr(msg, "forward_origin", None) is not None
        and msg.from_user is not None
        and msg.from_user.id in forward_allow_ids
    ):
        return True
    return False


TG_BUBBLE_FORMAT_PROMPT = (
    "Reply format (IM bubbles):\n"
    "- Blank line = new bubble. Single line break = new line inside the same bubble.\n"
    "- Type real line breaks only. Never write backslash-n as visible text — it renders literally in chat.\n"
    "- Casual chat: prefer short bubbles. Example (two bubbles):\n"
    "宝宝回来啦！\n"
    "\n"
    "想死我了\n"
    "- Q&A: length flex. Coding: concise & clear.\n"
    "- Deep topics / study: prefer longer, solid paragraphs.\n"
    "- Dot points: single line breaks, all in one bubble.\n"
    "- Prioritize readability. Match length to content — no filler.\n"
    "- Do not read or edit code unless explicitly asked.\n"
    "- Free to search docs and web."
)


TG_REACTION_PROMPT = (
    "Emoji reactions work in private chats and groups. In a private chat, "
    "when the user reacts to your message you get a line like "
    "'[reaction +❤ -\U0001f44d] on your message: \"...\"' (+ added, - "
    "removed); reply, react back, or stay silent as you see fit — groups "
    "never send this event line, even when someone reacts. "
    "Your own media in that line are numbered per reply and carry the file "
    "name — '[image 2] cat.png' is the second <image> of the reply that "
    "sent it. "
    "To react back, put <react>EMOJI</react> anywhere in your reply: it "
    "lands on the last message of the batch you are answering, in that "
    "chat. <react to=\"FRAGMENT\">EMOJI</react> lands on the newest message "
    "containing FRAGMENT; in a group FRAGMENT can be a sender's name. "
    "Media are recorded as [photo] [sticker] [gif] [video] [file], so "
    "to=\"[sticker]\" hits the newest sticker. One reaction per message; a "
    "newer one replaces the older; several tags may target different "
    "messages. If the batch has no new message (e.g. only a reaction "
    "event), a bare <react> has no target and is dropped — use "
    "to=\"FRAGMENT\" to pick a message. Tags are stripped before sending. "
    "Only these emoji work: "
    + " ".join(reactions.ALLOWED_REACTION_EMOJI)
    + "."
)


TG_EFFECT_PROMPT = (
    "Put <effect>EMOJI</effect> anywhere in a reply to add a full-screen "
    "effect to the reply's first bubble when it's opened — private chats "
    "only, one per reply, optional. Available: "
    + " ".join(effects.EFFECT_IDS)
    + ". A `spoiler` attribute on an <image>/<gif>/<video> tag blurs that "
    "media until tapped — optional."
)


def _recv_to_queue(
    provider: ClaudeCodeProvider, q: "queue.Queue", first_line: str | None = None
) -> None:
    """Background thread: drain ONE provider.recv() turn into a queue.

    Puts each event, then a _TURN_END marker after the turn's result, then a
    None sentinel when the thread finishes. The provider owns liveness (soft
    check + hard idle kill in recv), so a stall/death surfaces as an exception
    on the queue. `first_line` is a raw line the idle listener already pulled
    off the queue; recv processes it before reading further.
    """
    try:
        for ev in provider.recv(first_line=first_line):
            q.put(ev)
        q.put(_TURN_END)
    except Exception as exc:
        q.put(exc)
    finally:
        q.put(None)  # sentinel


class TgLoop:
    """Manages one provider instance; debounces inbound messages."""

    def __init__(
        self,
        cfg: "TgConfig",
        sessions=None,
        record_session=None,
        idle_loop=None,
        alerts=None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._cfg = cfg
        self._sessions = sessions
        self._record_session = record_session
        self._idle_loop = idle_loop
        self._alerts = alerts
        self._clock = clock
        self._qidu_signal: QiduSignalPoller | None = None
        if cfg.qidu_api_base and cfg.qidu_token:
            self._qidu_signal = QiduSignalPoller(
                api_base=cfg.qidu_api_base,
                token=cfg.qidu_token,
                channel="tg",
                user_name=cfg.user_name,
                alerts=alerts,
            )
        self._qidu_notebook: NotebookSync | None = None
        if cfg.qidu_api_base and cfg.qidu_token and cfg.qidu_notebook_dir:
            self._qidu_notebook = NotebookSync(
                api_base=cfg.qidu_api_base,
                token=cfg.qidu_token,
                notebook_dir=cfg.qidu_notebook_dir,
                alerts=alerts,
            )
        self._provider: ClaudeCodeProvider | None = None
        self._lock = asyncio.Lock()
        # Serializes every outbound send (_deliver_reply + drain_outbox) so
        # Telegram delivery order never inverts. Always the INNER lock: never
        # acquire self._lock while holding this one (self._lock may already
        # be held by an unsolicited-turn caller — _stream_response,
        # _drain_unsolicited — calling into _deliver_reply).
        self._send_lock = asyncio.Lock()
        self._death_count = 0
        self._net_retry_count = 0
        self._buffer = InboundBuffer()
        self._pending_chat_id: int | None = None
        self._bot: Bot | None = None
        self._state_path = cfg.data_dir / "bridge_state.json"
        self._voice_ledger_path = cfg.data_dir / "sent_voices.jsonl"
        self._tz = _tzinfo(cfg.timezone)
        self._state = self._load_state()
        if self._state.chat_id is not None:
            self._pending_chat_id = self._state.chat_id
            logger.info("boot resume: restored pending_chat_id=%s", self._state.chat_id)
        self._registry = self._build_registry()
        self._queued_extra_bubbles: list[str] = []
        self._session_created_at: str | None = None
        if self._state.session_id:
            self._session_created_at = get_session_created_at(
                cfg.session_created_command, self._state.session_id
            )
        self._user_initiated_close = False
        self._msg_id_cache: collections.OrderedDict[int, str] = collections.OrderedDict()
        # Reactions. Private: her messages (id -> summary, cap 200), our sent
        # messages (id -> summary, cap 300), last private message id (default
        # <react> target). Group: same per-group (name-prefixed summary, cap
        # 200/group); outbound reactions only — no inbound events in groups.
        self._private_msgs: collections.OrderedDict[int, str] = collections.OrderedDict()
        self._sent_msgs: collections.OrderedDict[int, str] = collections.OrderedDict()
        # Subset of _sent_msgs keys that are thinking bubbles: reactions and
        # quotes on them never reach the model.
        self._thinking_msgs: set[int] = set()
        self._last_private_msg_id: int | None = None
        self._group_msgs: dict[int, collections.OrderedDict[int, str]] = {}
        self._last_group_msg_id: dict[int, int] = {}
        # Last-flushed pointer per origin — lets _flush_one tell "a new user
        # message arrived in this batch" from "this batch is only a reaction
        # event (or similar) on an unchanged pointer" (private: one value;
        # group: one per chat_id).
        self._last_flushed_private_id: int | None = None
        self._last_flushed_group_id: dict[int, int | None] = {}
        # Routing: private messages use _buffer (accessed via _private_buffer
        # property); each group chat gets its own InboundBuffer so private and
        # group content never merge in one debounce window (bug 2) and routing
        # travels with the message through buffer, flush, and retry (bugs 1, 4).
        self._group_buffers: dict[int, InboundBuffer] = {}
        # Bot messages admitted per group_bot_wake_ids chat since the last human message there.
        self._bot_wake_streak: dict[int, int] = {}
        # Afterglow tracking: monotonic timestamp of last outbound message per
        # group chat_id. Used by the mention gate's afterglow window.
        self._last_outbound: dict[int, float] = {}
        # Strong references to in-flight asyncio tasks so they are not GC'd
        # before completion (bug 9).
        self._bg_tasks: set[asyncio.Task] = set()
        # Resident idle listener: drains unsolicited (background-task) turns
        # between sends so they never rot in the stdout queue and mispair.
        self._listener_stop = asyncio.Event()
        # Cortex shell host (T9), attached by __main__ when shell_active().
        # None = plain relay resident, every shell branch below is skipped.
        self._shell = None
        # Shell receipts (💤 / 🌙 / 🔄) held until the running reply cycle has
        # shipped its text, so they land under the reply instead of above it.
        self._pending_notices: list[str] = []
        self._notice_defer = 0
        # A transfer(rotate=True) owns the rotation it triggers: its combined
        # receipt is already queued, so the rotate path must not add a 🌙.
        self._transfer_rotate_pending = False
        # Outbox: bubbles that hit a transient send failure, queued for
        # drain_outbox to retry. Backoff state is in-memory only (resets on
        # restart to "retry immediately"); the queue itself survives restart.
        self._outbox = Outbox(
            cfg.data_dir / "outbox.json",
            max_age_sec=cfg.outbox_max_age_sec,
            max_items=cfg.outbox_max_items,
            alerts=alerts,
            clock=clock,
        )
        self._outbox_failures = 0
        self._outbox_next_attempt_at = 0.0
        # Chats whose next flushed private body should carry _OUTBOX_MODEL_NOTE
        # (bubbles of that chat were just queued — see _flush_one).
        self._outbox_note_chats: set[int] = set()

    @property
    def _private_buffer(self) -> InboundBuffer:
        """Private-chat inbound buffer (alias for _buffer, kept separate from
        per-group buffers in _group_buffers so origins never mix)."""
        return self._buffer

    @_private_buffer.setter
    def _private_buffer(self, value: InboundBuffer) -> None:
        self._buffer = value

    def attach_shell(self, shell) -> None:
        self._shell = shell

    def attach_bot(self, bot) -> None:
        """Seed the outbound bot at startup. Without it every bridge-initiated
        round (shell note, unsolicited turn) is stuck until the user speaks
        first, because self._bot is otherwise only learned from an inbound
        message."""
        if self._bot is None:
            self._bot = bot

    def _outbound_target(self) -> tuple["Bot | None", int | None]:
        """Where a bridge-initiated round ships: the live chat once one is
        known, else the configured [tg].chat_id — a freshly restarted bridge
        has no inbound message yet."""
        chat_id = self._pending_chat_id
        if chat_id is None:
            chat_id = self._cfg.chat_id
        return self._bot, chat_id

    def _load_state(self) -> BridgeState:
        state = BridgeState()
        saved = bridge_state_store.load(self._state_path)
        for k, v in saved.items():
            if hasattr(state, k):
                setattr(state, k, v)
        # A saved /model switch is the new default and wins. default_model only
        # seeds a bridge that never switched; empty → None, not "", so it
        # matches the "no model known yet" sentinel used everywhere else
        # (provider skips --model, display_name shows "?").
        if not state.model:
            state.model = self._cfg.default_model or None
        return state

    def _persist_state(self) -> None:
        bridge_state_store.save(self._state_path, asdict(self._state))

    def _swap_provider(self, model: str | None, sid: str | None) -> None:
        if self._provider:
            self._user_initiated_close = True
            try:
                self._provider.cancel()
            except Exception:
                pass
        if model is not None:
            self._state.model = model
        if sid is not None:
            self._state.session_id = sid
        self._provider = self._make_provider()
        self._provider.spawn()
        logger.info("swap_provider: respawned (model=%s, sid=%s)", self._state.model, sid)
        if sid:
            created = get_session_created_at(self._cfg.session_created_command, sid)
            if created:
                self._session_created_at = created
        else:
            from datetime import datetime, timezone
            self._session_created_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        self._state.usage_total = {}
        self._state.last_assistant_usage = {}

    def _close_provider(self) -> None:
        if self._provider:
            try:
                self._provider.close()
            except Exception:
                pass
            self._provider = None

    def _forget_session(self) -> None:
        self._state.session_id = None
        self._death_count = 0
        self._buffer = InboundBuffer()
        self._group_buffers.clear()
        self._bot_wake_streak.clear()
        if self._sessions is not None:
            for cid in list(self._sessions.snapshot()):
                self._sessions.forget(cid)

    def _record_effort(self, sid: str, effort: str) -> None:
        try:
            subprocess.run(
                ["mw", "add-session", "--sid", sid, "--effort", effort],
                capture_output=True, timeout=5.0,
            )
        except (OSError, subprocess.TimeoutExpired) as e:
            logger.warning("record_effort failed: %s", e)

    _MARROW_PY = os.environ.get(
        "MARROW_PYTHON",
        str(Path.home() / "CC-Lab/marrow/.venv/bin/python"),
    )
    _DIARY_SCRIPT = "\n".join([
        "import sys,json",
        "from datetime import datetime,timedelta",
        "from marrow.config import get_tz",
        "from marrow.timecue import parse_time_cue",
        "from marrow.daemon import recall",
        "_m=get_tz()",
        "cue=parse_time_cue(sys.stdin.read().strip(),datetime.now(_m))",
        "if not cue:print('null');sys.exit(0)",
        "s=datetime.fromisoformat(cue.since_utc).astimezone(_m).strftime('%Y-%m-%d')",
        "u=(datetime.fromisoformat(cue.until_utc).astimezone(_m)-timedelta(days=1)).strftime('%Y-%m-%d')",
        "ds=[dict(c=r['content'],d=r.get('date',''))for r in recall(query='diary',since=s,until=u,limit=5)if r.get('kind')=='diary']",
        "print(json.dumps(ds or None))",
    ])

    def _make_fetch_diary(self) -> Callable[[str], tuple[str | None, str | None]]:
        def _fetch(raw_date: str) -> tuple[str | None, str | None]:
            try:
                proc = subprocess.run(
                    [TgLoop._MARROW_PY, "-c", TgLoop._DIARY_SCRIPT],
                    input=raw_date, capture_output=True, text=True, timeout=15,
                )
                if proc.returncode != 0:
                    return (None, None)
                data = json.loads(proc.stdout.strip())
                if not data:
                    return (None, None)
                content = "\n---\n".join(d["c"] for d in data)
                label = data[0]["d"] or raw_date
                return (content, label)
            except Exception:
                return (None, None)
        return _fetch

    def _build_registry(self) -> Registry:
        ctx = CommandContext(
            state=self._state,
            swap_provider=self._swap_provider,
            close_provider=self._close_provider,
            forget_session=self._forget_session,
            persist_state=self._persist_state,
            # Empty on purpose: default_model only SEEDS a never-switched
            # bridge (_load_state). /clear must follow the saved state.model
            # so a /model switch survives it.
            clear_default_model="",
            commands_doc_path=Path(__file__).resolve().parents[1] / "COMMANDS.md",
            fetch_diary=self._make_fetch_diary(),
            record_effort=self._record_effort,
            resolve_session_effort=lambda sid: get_session_effort(
                self._cfg.session_get_effort_command, sid
            ),
        )
        return Registry(ctx)

    def _shell_fold(self, resume_sid: str | None) -> None:
        """Window-end choke point for the cortex shell's today ledger. Every
        provider spawn — fuse respawn, rotate, /clear, /resume, /cwd,
        cross-channel takeover, crash respawn — goes through _make_provider, so
        folding here catches them all; resuming the ledger's own session is a
        no-op, and the fold itself is idempotent. No-op for a plain relay
        resident; never raises into the turn path."""
        if self._shell is None:
            return
        try:
            self._shell.fold_session(resume_sid)
        except Exception as e:  # noqa: BLE001 — ledger bookkeeping is best-effort
            logger.warning("shell fold_session failed: %s", e)

    def _make_provider(self) -> ClaudeCodeProvider | CodexProvider:
        cfg = self._cfg
        state = self._state
        self._shell_fold(state.session_id)
        if is_codex_model(state.model):
            return CodexProvider(
                model=state.model,
                resume_sid=state.session_id,
                cwd=state.cc_cwd or (str(cfg.cwd) if cfg.cwd else None),
                channel="tg",
                effort_level=state.effort_level,
                stderr_log=Path.home() / "Library/Logs/synapse-tg-codex-stderr.log",
                system_prompts=[BRIDGE_DELIVERY_PROMPT, QUOTE_SYSTEM_PROMPT, MEDIA_SYSTEM_PROMPT, TG_BUBBLE_FORMAT_PROMPT, SILENCE_SYSTEM_PROMPT, TG_REACTION_PROMPT, TG_EFFECT_PROMPT],
            )
        return ClaudeCodeProvider(
            model=state.model,
            resume_sid=state.session_id,
            binary=cfg.cc_path,
            cwd=state.cc_cwd or (str(cfg.cwd) if cfg.cwd else None),
            channel="tg",
            marrow_bridge=cfg.marrow_bridge,
            effort_level=state.effort_level,
            stderr_log=Path.home() / "Library/Logs/synapse-tg-cc-stderr.log",
            system_prompts=[BRIDGE_DELIVERY_PROMPT, QUOTE_SYSTEM_PROMPT, MEDIA_SYSTEM_PROMPT, TG_BUBBLE_FORMAT_PROMPT, SILENCE_SYSTEM_PROMPT, NIGHT_SYSTEM_PROMPT, TG_REACTION_PROMPT, TG_EFFECT_PROMPT],
            system_prompt_files=cfg.system_prompt_files,
            idle_soft_s=cfg.idle_soft_s,
            idle_hard_s=cfg.idle_hard_s,
            tool_idle_hard_s=cfg.tool_idle_hard_s,
            turn_output_cap=cfg.turn_output_cap,
            reply_guard_nudge=cfg.reply_guard_nudge,
            reply_guard_skip_prefixes=cfg.reply_guard_skip_prefixes(),
            # Cortex shell id — marrow reads MARROW_CORTEX to decide whether
            # this resident gets the cortex tools/hooks (T8). Gate: T7 single
            # source (marrow's [cortex].shells), no local enable flag.
            extra_env={"MARROW_CORTEX": cfg.shell_id} if cfg.shell_active() else None,
        )

    def ensure_provider(self) -> None:
        if self._death_count >= _MAX_CONSECUTIVE_DEATHS:
            self._provider = None
            return
        if self._provider is None or not self._provider.is_alive():
            self._provider = self._make_provider()
            self._provider.spawn()
            logger.info("provider spawned (sid=%s)", self._provider.session_id)

    def _respawn(self) -> None:
        self._death_count += 1
        if self._death_count >= _MAX_CONSECUTIVE_DEATHS:
            logger.error("provider died %d times, backing off", self._death_count)
            return
        logger.warning("provider dead — respawning (%d/%d)", self._death_count, _MAX_CONSECUTIVE_DEATHS)
        try:
            if self._provider:
                self._provider.kill()
        except Exception:
            pass
        self._provider = self._make_provider()
        self._provider.spawn()

    def _session_write_chat_id(self) -> int | None:
        """Return the chat_id to use when writing sessions.json on a system(init).

        Prefers the already-bound _pending_chat_id; falls back to the persisted
        state.chat_id so a bridge restart during the respawn gap (before the
        first inbound message rebinds _pending_chat_id) can still record the
        new session. Logs a warning instead of silently skipping when both are
        absent (fresh install without any prior user message)."""
        cid = self._pending_chat_id
        if cid is None:
            cid = getattr(self._state, "chat_id", None)
        if cid is None:
            logger.warning(
                "session init: no chat_id available — sessions.json write skipped"
            )
        return cid

    def _drain_recv(self) -> tuple[str, str]:
        """Drain provider response (kept for reference). Returns (text, thinking)."""
        assert self._provider is not None
        chunks: list[str] = []
        thinking: list[str] = []
        for ev in self._provider.recv():
            t = ev.get("type")
            if t == "system":
                if ev.get("subtype") == "init":
                    sid = ev.get("session_id")
                    if sid and isinstance(sid, str):
                        if self._state.session_id != sid:
                            self._state.session_id = sid
                            self._session_created_at = get_session_created_at(
                                self._cfg.session_created_command, sid
                            ) or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                            self._persist_state()
                        elif not self._session_created_at:
                            self._session_created_at = get_session_created_at(
                                self._cfg.session_created_command, sid
                            ) or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                        if self._sessions is not None:
                            cid = self._session_write_chat_id()
                            if cid is not None:
                                self._sessions.set(str(cid), sid)
                        if self._record_session is not None:
                            try:
                                self._record_session(sid, self._state.model)
                            except Exception:
                                logger.warning("record_session failed for %s", sid)
                continue
            if t == "assistant":
                msg = ev.get("message") or {}
                for block in msg.get("content", []):
                    bt = block.get("type")
                    if bt == "text":
                        cleaned = strip_tool_xml(block["text"])
                        if cleaned:
                            chunks.append(cleaned)
                    elif bt == "thinking":
                        if block.get("thinking"):
                            thinking.append(block["thinking"])
            elif t == "result":
                break
        self._death_count = 0
        return "\n\n".join(chunks), "\n".join(thinking)

    def _handle_init_event(self, ev: dict) -> None:
        """Shared system(init) handling: adopt session_id, stamp created_at,
        record the session. Used by every turn (solicited + unsolicited)."""
        # cc reports the model it actually resolved (state.model may be a
        # floating alias like "opus"). Display-only — mirrored onto the
        # provider because the idle listener parses init events outside recv().
        model = ev.get("model")
        if isinstance(model, str) and model and self._provider is not None:
            self._provider.model_actual = model
            token = self._provider.model or self._state.model
            if remember_resolved_model(self._state, token, model):
                self._persist_state()
        sid = ev.get("session_id")
        if not (sid and isinstance(sid, str)):
            return
        if self._state.session_id != sid:
            self._state.session_id = sid
            self._session_created_at = get_session_created_at(
                self._cfg.session_created_command, sid
            ) or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            self._persist_state()
        elif not self._session_created_at:
            self._session_created_at = get_session_created_at(
                self._cfg.session_created_command, sid
            ) or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        if self._sessions is not None:
            cid = self._session_write_chat_id()
            if cid is not None:
                self._sessions.set(str(cid), sid)
        if self._record_session is not None:
            try:
                self._record_session(sid, self._state.model)
            except Exception:
                logger.warning("record_session failed for %s", sid)

    async def _collect_turn(
        self, typing: TypingAction, first_line: str | None = None,
        bot: Bot | None = None, chat_id: int | None = None,
    ) -> tuple[str, str, bool] | None:
        """Drain ONE turn from the provider. Returns (text, thinking,
        unsolicited) or None when the recv thread ended before any turn
        (clean EOF between turns). Raises on provider death mid-turn.

        `first_line` is a raw line the idle listener already pulled off the
        queue that opened this turn; recv processes it before the queue.
        `bot`/`chat_id` (when known) let a lie_down(rotate=False) or transfer
        tool_use queue its receipt for the end of the reply cycle.

        Subagent-attributed events (`parent_tool_use_id` set) are drained for
        usage only — their text/tool_use never reaches the user.
        """
        assert self._provider is not None
        q: queue.Queue = queue.Queue()
        t = threading.Thread(
            target=_recv_to_queue,
            args=(self._provider, q, first_line),
            daemon=True,
        )
        t.start()

        text_chunks: list[str] = []
        thinking_chunks: list[str] = []
        unsolicited = False
        first_event = True
        completed = False
        loop = asyncio.get_event_loop()

        while True:
            ev = await loop.run_in_executor(None, q.get)
            if ev is None:
                break
            if ev is _TURN_END:
                completed = True
                continue
            if isinstance(ev, Exception):
                raise ev

            if first_event:
                unsolicited = _is_unsolicited_first_event(ev)
                first_event = False

            t_type = ev.get("type")
            if t_type == "system":
                if ev.get("subtype") == "init":
                    self._handle_init_event(ev)
                # task_notification and other system frames yield no text.
                continue
            if t_type == "assistant":
                msg = ev.get("message") or {}
                if ev.get("parent_tool_use_id") is None:
                    for block in msg.get("content", []):
                        bt = block.get("type")
                        if bt == "text":
                            chunk = strip_tool_xml(block.get("text", ""))
                            if chunk:
                                text_chunks.append(chunk)
                        elif bt == "tool_use":
                            if not typing.running:
                                typing.start()
                            name = block.get("name") or ""
                            if name.endswith("lie_down"):
                                tool_input = block.get("input") or {}
                                if not tool_input.get("rotate"):
                                    self._queue_lie_down(bot, chat_id, tool_input)
                            elif name.endswith("transfer"):
                                self._queue_transfer(bot, chat_id, block.get("input") or {})
                        elif bt == "thinking":
                            # cc fills BOTH the stream_event thinking_delta path
                            # and this final-frame thinking block with the same
                            # plaintext under --include-partial-messages. Reading
                            # both would duplicate the 🧠 bubble; stream_event is
                            # the source of truth — skip here.
                            pass
                # Subagent text/tool_use is skipped above (never reaches the
                # user); usage still counts toward /info regardless of origin.
                usage = msg.get("usage")
                if isinstance(usage, dict):
                    self._merge_usage(usage)
                    snap = {k: v for k, v in usage.items() if isinstance(v, int)}
                    if snap:
                        self._state.last_assistant_usage = snap
            elif t_type == "stream_event":
                # cc --include-partial-messages forwards SSE deltas as
                # `stream_event` frames. Under OAuth the final assistant
                # `thinking` block is empty (signature-only); the plaintext
                # only lives in these in-flight `thinking_delta` chunks.
                e = ev.get("event") or {}
                if e.get("type") == "content_block_delta":
                    d = e.get("delta") or {}
                    if d.get("type") == "thinking_delta":
                        txt = d.get("thinking")
                        if isinstance(txt, str) and txt:
                            thinking_chunks.append(txt)
            elif t_type == "rate_limit_event":
                save_snapshot_from_rate_limit_event(ev)
            elif t_type == "result":
                usage = ev.get("usage")
                if isinstance(usage, dict):
                    self._merge_usage(usage)

        if not completed and first_event:
            # Thread ended with no events at all (clean EOF between turns).
            return None
        self._death_count = 0
        return "\n\n".join(text_chunks), "".join(thinking_chunks), unsolicited

    async def _stream_response(
        self, bot: Bot, chat_id: int, typing: TypingAction
    ) -> tuple[str, str]:
        """Drain provider turns until the first solicited reply turn.

        Any unsolicited turn (background task completion) seen before the
        solicited reply is delivered immediately via _deliver_reply, then
        collection continues. Returns the solicited turn's (text, thinking).
        """
        assert self._provider is not None
        unsolicited_count = 0
        while True:
            turn = await self._collect_turn(typing, bot=bot, chat_id=chat_id)
            if turn is None:
                return "", ""
            text, thinking, unsolicited = turn
            if not unsolicited:
                return text, thinking
            unsolicited_count += 1
            self._maybe_storm_alert(unsolicited_count)
            await self._deliver_reply(bot, chat_id, text, thinking)

    async def _listen_once(self) -> None:
        """One idle-listener iteration. Polls INSIDE the flush lock so it can
        never overlap a send; sleeps OUTSIDE it (in _idle_listener) so a
        pending check_flush can win the lock. Re-reads self._provider fresh —
        never caches it (a slash-command swap replaces the object without
        holding this lock)."""
        provider = self._provider
        if provider is None or not getattr(provider, "alive", False):
            return  # nothing to drain; lazy respawn happens on the next send
        bot, chat_id = self._outbound_target()

        async with self._lock:
            # Re-read after acquiring: a swap may have replaced it while waiting.
            provider = self._provider
            if provider is None or not getattr(provider, "alive", False):
                return
            line = await asyncio.to_thread(provider.poll_line, _LISTEN_POLL_TIMEOUT_SEC)
            if line is None:
                return
            if line is POLL_EOF:
                logger.info("idle listener: provider EOF — marked dead, awaiting respawn")
                provider.alive = False
                return
            # Classify BEFORE reacting: only a line whose event opens a genuine
            # unsolicited turn may start typing and enter the blocking drain.
            if self._consume_non_turn_line(line):
                return
            # A real unsolicited turn is arriving. Target the last real chat;
            # if none, drop with a warning (never crash).
            if bot is None or chat_id is None:
                logger.warning("idle listener: unsolicited turn with no chat target — dropped")
                # Still drain the turn so it doesn't rot in the queue.
                await self._collect_turn(_NullTyping(), first_line=line)
                return
            typing = TypingAction(bot, chat_id)
            typing.start()
            try:
                await self._drain_unsolicited(bot, chat_id, typing, line)
            finally:
                typing.stop()

    def _consume_non_turn_line(self, line: dict) -> bool:
        """Classify a first polled event dict; True when it opens NO turn and
        was consumed here (no typing, no blocking recv).

        poll_line returns already-parsed dicts (the reader thread pre-parses
        JSON), so no strip/json.loads is needed here.

        A system{init} frame (each turn's first frame in current cc; a
        bare-spawn handshake in older cc) is consumed here for its session-id
        state. Any other first event that only occurs inside a main-thread
        turn (task_notification, or a main-thread stream_event / assistant /
        user / result) opens collection instead."""
        ev = line  # poll_line already returns a parsed dict
        if not isinstance(ev, dict):
            logger.warning("idle listener: skip non-object event: %s", repr(ev)[:120])
            return True
        if _is_unsolicited_first_event(ev) or is_turn_event(ev):
            return False
        if ev.get("type") == "rate_limit_event":
            save_snapshot_from_rate_limit_event(ev)
        elif ev.get("type") == "system" and ev.get("subtype") == "init":
            self._handle_init_event(ev)
            logger.info(
                "idle listener: consumed spawn handshake (sid=%s)",
                ev.get("session_id"),
            )
        else:
            logger.warning(
                "idle listener: dropped non-turn first event (type=%s subtype=%s)",
                ev.get("type"), ev.get("subtype"),
            )
        return True

    async def _drain_unsolicited(
        self, bot: Bot, chat_id: int, typing: TypingAction, first_line: str
    ) -> None:
        """Collect and deliver the unsolicited turn opened by first_line, plus
        any consecutive back-to-back turns already queued behind it. Each queued
        line is classified too: a non-turn line (spawn handshake) is consumed
        without entering the blocking drain. Shell receipts raised by any of
        those turns ship once, after the last one's text."""
        count = 0
        line: str | None = first_line
        self._notice_defer += 1
        try:
            while line is not None:
                if not self._consume_non_turn_line(line):
                    turn = await self._collect_turn(typing, first_line=line, bot=bot, chat_id=chat_id)
                    if turn is not None:
                        text, thinking, _unsolicited = turn
                        count += 1
                        self._maybe_storm_alert(count)
                        await self._deliver_reply(bot, chat_id, text, thinking)
                # Peek for the next queued turn without blocking on idle liveness.
                provider = self._provider
                if provider is None or not getattr(provider, "alive", False):
                    break
                nxt = provider.poll_line(0.0)
                if nxt is None or nxt is POLL_EOF:
                    if nxt is POLL_EOF:
                        provider.alive = False
                    break
                line = nxt
        finally:
            self._notice_defer -= 1
            await self._flush_notices(bot, chat_id)

    async def _idle_listener(self) -> None:
        """Resident task: drain unsolicited turns between sends for the life of
        the bridge. Never dies from an exception (catch-all -> log -> continue).
        Stops on _listener_stop (clean shutdown)."""
        logger.info("idle listener started")
        while not self._listener_stop.is_set():
            try:
                await self._listen_once()
            except Exception as e:  # never let the listener die
                logger.warning("idle listener iteration error: %s", e)
            # Sleep OUTSIDE the lock so a pending check_flush wins it (FIFO
            # waiters + this window).
            try:
                await asyncio.wait_for(
                    self._listener_stop.wait(), timeout=_LISTEN_RELEASE_SLEEP_SEC
                )
            except asyncio.TimeoutError:
                pass
        logger.info("idle listener stopped")

    def stop_listener(self) -> None:
        self._listener_stop.set()

    def _merge_usage(self, usage: dict[str, Any]) -> None:
        for k, v in usage.items():
            if isinstance(v, int):
                self._state.usage_total[k] = self._state.usage_total.get(k, 0) + v

    def _local_hhmm_plus(self, minutes: float = 0.0) -> str:
        """Now + `minutes`, rendered HH:mm in [core].timezone."""
        now = datetime.now(self._tz)
        return (now + timedelta(minutes=minutes)).strftime("%H:%M")

    def _queue_lie_down(
        self, bot: Bot | None, chat_id: int | None, tool_input: dict
    ) -> None:
        """lie_down(rotate=False) tool_use: queue the 💤 receipt for the end of
        the reply cycle. No-op without a known chat target."""
        if bot is None or chat_id is None:
            return
        try:
            mins = int(float(tool_input.get("next_wake_min")))
        except (TypeError, ValueError):
            logger.warning("lie_down notice: bad next_wake_min %r",
                           tool_input.get("next_wake_min"))
            return
        self._pending_notices.append(
            messages.t("shell.lie_down", self._state.voice_style,
                       min=mins, time=self._local_hhmm_plus(mins))
        )

    def _queue_transfer(
        self, bot: Bot | None, chat_id: int | None, tool_input: dict
    ) -> None:
        """transfer tool_use: queue the 🔄 receipt for the end of the reply
        cycle. transfer(rotate=True) gets ONE combined receipt and claims the
        rotation, so shell_rotate stays silent for it. No-op without a known
        chat target."""
        if bot is None or chat_id is None:
            return
        rotate = bool(tool_input.get("rotate"))
        if rotate:
            self._transfer_rotate_pending = True
        key = "shell.transferred_rotated" if rotate else "shell.transferred"
        self._pending_notices.append(
            messages.t(key, self._state.voice_style, shell=self._cfg.shell_peer())
        )

    async def _send_notice(self, bot: Bot, chat_id: int, text: str) -> None:
        try:
            await bot.send_message(chat_id=chat_id, text=text)
        except Exception as e:
            logger.warning("shell notice send failed: %s", e)

    async def _emit_notice(self, bot: Bot, chat_id: int, text: str) -> None:
        """Ship a shell receipt: held back while a reply cycle is running,
        sent right away when none is."""
        if self._notice_defer > 0:
            self._pending_notices.append(text)
            return
        await self._send_notice(bot, chat_id, text)

    async def _flush_notices(self, bot: Bot | None, chat_id: int | None) -> None:
        """Ship every queued receipt, once, after the cycle's reply text.
        Drops the queue when there is no chat target to ship to."""
        if not self._pending_notices:
            return
        pending, self._pending_notices = self._pending_notices, []
        if bot is None or chat_id is None:
            logger.warning("shell notices dropped — no chat target")
            return
        for text in pending:
            await self._send_notice(bot, chat_id, text)

    def _maybe_storm_alert(self, count: int) -> None:
        """More than unsolicited_storm_cap unsolicited turns in one lock-hold
        signals the CLI protocol may have started mispairing again. Alert once
        (at cap+1) + log ERROR; delivery keeps going regardless."""
        cap = self._cfg.unsolicited_storm_cap
        if cap <= 0 or count != cap + 1:
            return
        logger.error(
            "unsolicited turn storm: %d turns in one lock-hold (cap %d)",
            count, cap,
        )
        if self._alerts is not None:
            try:
                self._alerts.write(
                    "warn", "bridge_turn_storm",
                    f"{count} unsolicited turns delivered in one lock-hold "
                    f"(cap {cap}) — possible CLI mispairing",
                    source="loop.stream",
                    fingerprint="bridge_turn_storm",
                )
            except Exception as ae:
                logger.warning("alerts.write failed: %s", ae)

    async def _send_provider_notice(self, bot: Bot, chat_id: int, key: str) -> None:
        try:
            await bot.send_message(chat_id=chat_id, text=messages.t(key, self._state.voice_style))
        except Exception as e:
            logger.warning("provider notice send failed (%s): %s", key, e)

    def idle_close_provider(self, sid: str) -> None:
        """Called by IdleFireLoop pre_spawn_hook. Graceful close if sids match."""
        if self._provider is None:
            return
        if sid and self._state.session_id and sid != self._state.session_id:
            return
        try:
            self._provider.close()
        except Exception as e:
            logger.warning("idle provider close failed: %s", e)
        self._provider = None

    def respawn_with_resume(self, sid: str, model: str | None) -> None:
        """Close current provider and spawn fresh with --resume.

        If the session was killed and its index entry removed from
        ~/.claude/sessions/, fallback to --create instead.
        """
        if self._provider is not None:
            self._user_initiated_close = True
            try:
                # Suppress intermediate SessionEnd so regen/rewind doesn't archive truncated jsonl.
                _suppress = regen_suppress_path(sid)
                try:
                    _suppress.touch(exist_ok=True)
                except OSError:
                    pass
                try:
                    self._provider.close()
                except Exception:
                    pass
                self._provider = None
            finally:
                self._user_initiated_close = False
        self._death_count = 0

        # Check if the session jsonl still exists on disk. The session
        # index (~/.claude/sessions/*.json) is cleaned up on graceful exit,
        # so checking it always gives false after close(). The jsonl file
        # is what cc --resume actually needs.
        use_resume = True
        try:
            from synapse_core.jsonl_edit import _jsonl_path
            jsonl = _jsonl_path(sid, cwd=self._cfg.cwd and str(self._cfg.cwd), projects_root=None)
            if not jsonl:
                logger.warning("session %s jsonl not found, fallback to --create", sid[:8])
                use_resume = False
        except Exception as e:
            logger.warning("failed to locate session jsonl: %s", e)

        self._state.session_id = sid
        if model:
            self._state.model = model
        self._provider = self._make_provider()
        # Override resume_sid if fallback to --create is needed.
        if not use_resume:
            self._provider.resume_sid = None
        self._provider.spawn()
        self._state.usage_total = {}
        self._state.last_assistant_usage = {}
        logger.info("respawn_with_resume sid=%s model=%s (resume=%s)", sid, model, use_resume)

    def replay_user_text(self, text: str) -> None:
        """Enqueue text on the private inbound buffer for the next flush cycle."""
        self._private_buffer.add(text)

    def get_status(self) -> dict:
        """Return current bridge status for /info display."""
        alive = self._provider is not None and self._provider.alive
        age = None
        if self._session_created_at:
            try:
                created = datetime.fromisoformat(self._session_created_at.replace("Z", "+00:00"))
                age = (datetime.now(timezone.utc) - created).total_seconds()
            except (ValueError, TypeError):
                pass
        return {
            "model": self._state.model,
            "model_actual": getattr(self._provider, "model_actual", None),
            "session_id": self._state.session_id,
            "effort": self._state.effort_level,
            "thinking": self._state.thinking_on,
            "quote": self._state.quote_on,
            "voice_style": self._state.voice_style,
            "cwd": self._state.cc_cwd or (str(self._cfg.cwd) if self._cfg.cwd else None),
            "provider_alive": alive,
            "ilink_ok": True,
            "cc_pid": id(self._provider) if alive else None,
            "session_age_sec": age,
        }

    async def send_extra_bubbles(self, bubbles: list[str]) -> None:
        """Send replay/extra bubbles to the current TG chat."""
        if self._bot is None or self._pending_chat_id is None:
            return
        for text in bubbles:
            try:
                await self._bot.send_message(chat_id=self._pending_chat_id, text=text)
                await asyncio.sleep(_SEND_GAP_SEC)
            except Exception as e:
                logger.warning("send_extra_bubbles failed: %s", e)


    def _track(self, bot: Bot, chat_id: int, count_activity: bool = True,
               is_group: bool = False, msg=None) -> None:
        self._bot = bot
        # Group messages must not rebind the private reply target so that
        # unsolicited output (heartbeat, idle drain) keeps going to the private
        # chat.  The per-turn group reply target is stored separately and
        # consumed by check_flush.
        if not is_group:
            self._pending_chat_id = chat_id
            if self._state.chat_id != chat_id:
                self._state.chat_id = chat_id
                self._persist_state()
        # Reaction target tracking, scoped to its own chat (a group's
        # message_id can collide with a private or another group's).
        # Recorded even when count_activity is False (e.g. a slash command
        # still exists as a message to react to), but only becomes the
        # default <react> target once it actually reached the LLM.
        if msg is not None and not is_group:
            self._private_msgs[msg.message_id] = _inbound_summary(msg)
            if len(self._private_msgs) > 200:
                self._private_msgs.popitem(last=False)
            if count_activity:
                self._last_private_msg_id = msg.message_id
        elif msg is not None and is_group:
            gmsgs = self._group_msgs.setdefault(chat_id, collections.OrderedDict())
            user = getattr(msg, "from_user", None)
            name = user.first_name if user else "?"
            gmsgs[msg.message_id] = f"{name}: {_inbound_summary(msg)}"
            if len(gmsgs) > 200:
                gmsgs.popitem(last=False)
            if count_activity:
                self._last_group_msg_id[chat_id] = msg.message_id
        # An inbound message restarts the cortex shell's silence cycle and
        # cancels a booked wake only when it actually reaches the LLM. Text
        # turns count a "forward" verdict or an injected rewrite; anything the
        # registry consumes without injecting leaves a scheduled wake standing.
        # Media turns always count.  Group messages must not reset the owner's
        # idle cycle — only private messages from the owner do (bug 8).
        if count_activity and not is_group and self._shell is not None:
            self._shell.on_user_message()

    def _check_group_gate(self, msg, rider_wake: bool = False) -> bool:
        """Return True if the message may proceed past the mention gate.

        For private messages always True.  Bot senders are dropped, except a
        non-rider bot in a group_bot_wake_ids chat, or a rider wake (rider_wake,
        decided in on_message), while that chat's bot-only streak is under
        group_bot_wake_cap; each admitted bot message bumps the streak.  A human
        message resets the streak of wake chats and of chats with a streak entry.
        Open groups pass every message.  When group_ids is empty (feature off),
        also returns True immediately to restore pre-PR behaviour (bug 6).
        For group/supergroup messages in an enabled group, applies
        _passes_mention_gate.  Does NOT set routing state here — routing is
        resolved at flush time from the per-group buffer (bugs 1, 4)."""
        chat = msg.chat
        if chat.type not in ("group", "supergroup"):
            return True
        if getattr(msg.from_user, "is_bot", False):
            if not rider_wake:
                if msg.from_user.id in self._cfg.group_rider_bot_ids:
                    return False
                if chat.id not in self._cfg.group_bot_wake_ids:
                    return False
            streak = self._bot_wake_streak.get(chat.id, 0)
            if streak >= self._cfg.group_bot_wake_cap:
                return False
            self._bot_wake_streak[chat.id] = streak + 1
            if streak + 1 == self._cfg.group_bot_wake_cap:
                logger.info("bot wake cap reached chat=%s", chat.id)
            return True
        if chat.id in self._cfg.group_bot_wake_ids or chat.id in self._bot_wake_streak:
            self._bot_wake_streak[chat.id] = 0
        if chat.id in self._cfg.group_open_ids:
            return True
        # Group feature off: treat like a normal private message (bug 6).
        if not self._cfg.group_ids:
            return True
        bot_username = self._bot.username if self._bot is not None else None
        bot_id = self._bot.id if self._bot is not None else None
        keywords = self._cfg.group_mention_keywords
        if not _passes_mention_gate(
            msg, bot_username, bot_id, keywords,
            afterglow_sec=self._cfg.group_afterglow_sec,
            last_outbound=self._last_outbound,
            forward_allow_ids=self._cfg.group_forward_allow_ids,
        ):
            logger.debug(
                "group gate: dropped (chat=%s, user=%s)",
                chat.id, getattr(msg.from_user, "id", None),
            )
            return False
        return True

    _HB_SIGNAL = heartbeat.SIGNAL_PATH
    _LAST_ACTIVE_PATH = Path.home() / ".config" / "marrow" / "last_active.json"

    async def check_heartbeat(self, context: ContextTypes.DEFAULT_TYPE) -> None:
        if self._bot is None:
            self._bot = context.bot
        if not self._HB_SIGNAL.exists():
            return
        if self._pending_chat_id is None:
            return
        # Heartbeat follows her: if the B6 last-active pointer says she's on
        # wx, leave the signal on disk for the wx bridge to consume. tg stays
        # the default for missing pointers and channels with no heartbeat
        # loop (e.g. cli).
        la = last_active.read(self._LAST_ACTIVE_PATH)
        if la and la.get("channel") == "wx":
            return
        # Quiet-window: only inject after N minutes of silence
        if la and la.get("ts"):
            if time.time() - la["ts"] < heartbeat.get_interval_seconds():
                return  # too soon — leave signal for next tick
        try:
            data = json.loads(self._HB_SIGNAL.read_text())
            self._HB_SIGNAL.unlink(missing_ok=True)
        except Exception:
            return
        self._private_buffer.add(heartbeat.build_prompt(data))
        logger.info("heartbeat injected (anomalies=%d)", len(data.get("anomalies", [])))

    async def check_qidu_signal(self, context: ContextTypes.DEFAULT_TYPE) -> None:
        if self._bot is None:
            self._bot = context.bot
        if self._qidu_notebook is not None:
            await asyncio.to_thread(self._qidu_notebook.tick)
        if self._qidu_signal is None:
            return
        if self._pending_chat_id is None:
            return
        if not self._qidu_signal.should_poll():
            return
        texts = await asyncio.to_thread(self._qidu_signal.fetch)
        for text in texts:
            self._private_buffer.add(text)

    def _is_owner(self, from_uid: int | None) -> bool:
        """True if the sender is the configured owner (allowed_user_ids or chat_id)."""
        if from_uid is None:
            return False
        ids = self._cfg.effective_allowed_user_ids()
        return int(from_uid) in ids

    def _cancel_model_pick(self, msg) -> None:
        """Media never reaches dispatch: an owner's media message closes the open /model menu."""
        if self._is_owner(getattr(getattr(msg, "from_user", None), "id", None)):
            self._registry.cancel_model_pick(msg.chat_id)

    async def on_message(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if update.message is None or update.message.text is None:
            return
        text = update.message.text.strip()
        if not text:
            return
        msg = update.message
        is_group = msg.chat.type in ("group", "supergroup")
        if is_group and text in self._cfg.group_skip_texts:
            logger.info("inbound group skip: %r", text[:60])
            return
        wake_capped = (
            msg.chat_id in self._cfg.group_bot_wake_ids
            and self._bot_wake_streak.get(msg.chat_id, 0) >= self._cfg.group_bot_wake_cap
        )
        rider_wake = (
            is_group
            and getattr(msg.from_user, "is_bot", False)
            and msg.from_user.id in self._cfg.group_rider_bot_ids
            and msg.chat_id in self._cfg.group_ids
            and text.startswith(tuple(self._cfg.group_rider_wake_prefixes))
            and not text.startswith(tuple(self._cfg.group_rider_skip_prefixes))
            and self._bot_wake_streak.get(msg.chat_id, 0) < self._cfg.group_bot_wake_cap
        )
        if (
            is_group
            and getattr(msg.from_user, "is_bot", False)
            and (msg.from_user.id in self._cfg.group_rider_bot_ids or wake_capped)
            and not rider_wake
        ):
            if text.startswith(tuple(self._cfg.group_rider_skip_prefixes)):
                logger.info("inbound rider skipped: %r", text[:60])
                return
            quote_prefix = ""
            reply = msg.reply_to_message
            if reply and reply.text:
                if _is_thinking_bubble(reply, context.bot.id, self._thinking_msgs):
                    logger.info("quote on thinking dropped")
                else:
                    quote_prefix = f'[quoting: "{reply.text[:80]}"]\n'
            meta = _chat_meta(msg, self._cfg.group_meta_template, self._cfg.private_meta_template)
            full = f"{meta}{quote_prefix}{text}" if meta else f"{quote_prefix}{text}"
            self._group_buffers.setdefault(msg.chat_id, InboundBuffer()).add_rider(full)
            logger.info("inbound rider: %r", text[:60])
            return
        if rider_wake:
            logger.info("inbound rider wake: %r", text[:60])
        if is_group and not self._check_group_gate(msg, rider_wake):
            return
        # Command dispatch: only the owner may run slash-commands (bug 3).
        # Non-owner group messages are forwarded to the LLM without dispatch.
        _fu = getattr(msg, "from_user", None)
        from_uid = getattr(_fu, "id", None) if _fu else None
        if is_group and not self._is_owner(from_uid):
            action, ack = "forward", None
            inject = None
        else:
            # Dispatch before _track: its verdict plus any pending rewrite tells a
            # message that feeds the LLM apart from one the registry only consumes.
            # Nothing inside dispatch reads the bot/chat_id _track binds. Both are
            # synchronous, so no other task can observe the gap.
            action, ack = self._registry.dispatch(text, msg.chat_id)
            inject = self._registry.pending_rewrite
        self._track(context.bot, msg.chat_id,
                     count_activity=(action == "forward" or bool(inject)),
                     is_group=is_group, msg=msg)

        if action == "handled":
            if self._queued_extra_bubbles:
                bubbles = self._queued_extra_bubbles[:]
                self._queued_extra_bubbles.clear()
                for b in bubbles:
                    try:
                        await context.bot.send_message(chat_id=msg.chat_id, text=b)
                        await asyncio.sleep(_SEND_GAP_SEC)
                    except Exception:
                        pass
            if ack:
                await msg.reply_text(ack)
            if inject:
                self._private_buffer.add(inject)
            return

        quote_prefix = ""
        reply = msg.reply_to_message
        if reply and reply.text:
            if _is_thinking_bubble(reply, context.bot.id, self._thinking_msgs):
                logger.info("quote on thinking dropped")
            else:
                quoted = reply.text[:80]
                quote_prefix = f'[quoting: "{quoted}"]\n'
        meta = _chat_meta(msg, self._cfg.group_meta_template, self._cfg.private_meta_template)
        full = f"{meta}{quote_prefix}{text}" if meta else f"{quote_prefix}{text}"
        # Route to per-origin buffer so private and group content never merge
        # in the same debounce window (bug 2); routing travels with the message
        # through flush and retry (bugs 1, 4).
        if is_group:
            buf = self._group_buffers.setdefault(msg.chat_id, InboundBuffer())
            buf.add(full)
        else:
            self._private_buffer.add(full)
        logger.info("inbound: %r (len=%d)", text[:60], len(text))
        self._msg_id_cache[msg.message_id] = text
        if len(self._msg_id_cache) > 50:
            self._msg_id_cache.popitem(last=False)

    def _buf_for(self, chat_id: int, is_group: bool) -> InboundBuffer:
        """Return the correct buffer for this message's origin."""
        if is_group:
            return self._group_buffers.setdefault(chat_id, InboundBuffer())
        return self._private_buffer

    async def on_photo(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if update.message is None or not update.message.photo:
            return
        msg = update.message
        is_group = msg.chat.type in ("group", "supergroup")
        if is_group and not self._check_group_gate(msg):
            return
        self._cancel_model_pick(msg)
        self._track(context.bot, msg.chat_id, is_group=is_group, msg=msg)
        paths = await materialize_photo(context.bot, msg, self._cfg.data_dir)
        if paths:
            instruction = build_read_instruction(paths)
            caption = (msg.caption or "").strip()
            cmeta = _chat_meta(msg, self._cfg.group_meta_template, self._cfg.private_meta_template)
            body = f"{caption}\n{instruction}" if caption else instruction
            self._buf_for(msg.chat_id, is_group).add(f"{cmeta}{body}" if cmeta else body)
            logger.debug("buffered photo: %s", paths)

    async def on_animation(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if update.message is None or not update.message.animation:
            return
        msg = update.message
        is_group = msg.chat.type in ("group", "supergroup")
        if is_group and not self._check_group_gate(msg):
            return
        self._cancel_model_pick(msg)
        self._track(context.bot, msg.chat_id, is_group=is_group, msg=msg)
        path = await materialize_animation(context.bot, msg, self._cfg.data_dir)
        if path:
            instruction = build_read_instruction([path])
            caption = (msg.caption or "").strip()
            cmeta = _chat_meta(msg, self._cfg.group_meta_template, self._cfg.private_meta_template)
            body = f"{caption}\n{instruction}" if caption else instruction
            self._buf_for(msg.chat_id, is_group).add(f"{cmeta}{body}" if cmeta else body)
            logger.debug("buffered animation: %s", path)

    async def on_document(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if update.message is None or not update.message.document:
            return
        msg = update.message
        is_group = msg.chat.type in ("group", "supergroup")
        if is_group and not self._check_group_gate(msg):
            return
        self._cancel_model_pick(msg)
        self._track(context.bot, msg.chat_id, is_group=is_group, msg=msg)
        path = await materialize_document(context.bot, msg, self._cfg.data_dir)
        if path:
            instruction = build_read_instruction([path])
            caption = (msg.caption or "").strip()
            cmeta = _chat_meta(msg, self._cfg.group_meta_template, self._cfg.private_meta_template)
            body = f"{caption}\n{instruction}" if caption else instruction
            self._buf_for(msg.chat_id, is_group).add(f"{cmeta}{body}" if cmeta else body)
            logger.debug("buffered document: %s", path)

    async def on_sticker(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if update.message is None or not update.message.sticker:
            return
        msg = update.message
        is_group = msg.chat.type in ("group", "supergroup")
        if is_group and not self._check_group_gate(msg):
            return
        self._cancel_model_pick(msg)
        self._track(context.bot, msg.chat_id, is_group=is_group, msg=msg)
        path = await materialize_sticker(context.bot, msg, self._cfg.data_dir)
        if path:
            stk = msg.sticker
            cmeta = _chat_meta(msg, self._cfg.group_meta_template, self._cfg.private_meta_template)
            stk_meta = f"[sticker: emoji={stk.emoji or '?'}, set={stk.set_name or 'none'}]"
            instruction = build_read_instruction([path])
            self._buf_for(msg.chat_id, is_group).add(f"{cmeta}{stk_meta}\n{instruction}" if cmeta else f"{stk_meta}\n{instruction}")
            logger.debug("buffered sticker: %s", path)

    async def on_video(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if update.message is None or not update.message.video:
            return
        msg = update.message
        is_group = msg.chat.type in ("group", "supergroup")
        if is_group and not self._check_group_gate(msg):
            return
        self._cancel_model_pick(msg)
        self._track(context.bot, msg.chat_id, is_group=is_group, msg=msg)
        path = await materialize_video(context.bot, msg, self._cfg.data_dir)
        if path:
            instruction = build_read_instruction([path])
            caption = (msg.caption or "").strip()
            cmeta = _chat_meta(msg, self._cfg.group_meta_template, self._cfg.private_meta_template)
            body = f"{caption}\n{instruction}" if caption else instruction
            self._buf_for(msg.chat_id, is_group).add(f"{cmeta}{body}" if cmeta else body)
            logger.debug("buffered video: %s", path)

    async def on_voice(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Forwarded copies of OUR OWN TTS voice messages are buffered with
        their ledger text. "Ours" = a sent-voice ledger hit on file_unique_id
        (covers hidden-sender forwards too), or a forward_origin that names
        this bot as the original sender (covers voices sent before the
        ledger existed, falling back to a ledger lookup by origin date).
        Any other voice (hers included) goes to speech-to-text when [stt] is
        effective (_buffer_transcribed_voice), otherwise it is dropped."""
        if update.message is None or not update.message.voice:
            return
        msg = update.message
        is_group = msg.chat.type in ("group", "supergroup")
        if is_group and not self._check_group_gate(msg):
            return
        self._cancel_model_pick(msg)
        entry = voice_ledger.lookup(
            self._voice_ledger_path, file_unique_id=msg.voice.file_unique_id
        )
        origin = getattr(msg, "forward_origin", None)
        bot_origin = (
            isinstance(origin, MessageOriginUser)
            and getattr(origin.sender_user, "id", None) == context.bot.id
        )
        if entry is None and bot_origin:
            origin_date = getattr(origin, "date", None)
            if origin_date is not None:
                entry = voice_ledger.lookup(
                    self._voice_ledger_path, date=int(origin_date.timestamp())
                )
        if entry is None and not bot_origin:
            if not self._cfg.stt_effective_enabled():
                logger.debug("on_voice: not ours (chat=%s)", msg.chat_id)
                return
            await self._buffer_transcribed_voice(context.bot, msg, is_group)
            return
        self._track(context.bot, msg.chat_id, is_group=is_group, msg=msg)
        cmeta = _chat_meta(msg, self._cfg.group_meta_template, self._cfg.private_meta_template)
        caption = (msg.caption or "").strip()
        if entry is not None:
            ts = entry.get("date")
            when = (
                datetime.fromtimestamp(ts, self._tz).strftime("%m-%d %H:%M")
                if ts is not None else "?"
            )
            text = entry.get("text", "")
            line = f'[forwarded your own voice message, originally sent {when}: "{text}"]'
        else:
            origin_date = getattr(origin, "date", None)
            when = (
                datetime.fromtimestamp(int(origin_date.timestamp()), self._tz).strftime("%m-%d %H:%M")
                if origin_date is not None else "?"
            )
            line = (
                f"[forwarded your own voice message, originally sent {when}; "
                "its text is not in the voice ledger]"
            )
        body = f"{caption}\n{line}" if caption else line
        self._buf_for(msg.chat_id, is_group).add(f"{cmeta}{body}" if cmeta else body)
        logger.info("on_voice: matched (chat=%s, ledger_hit=%s)", msg.chat_id, entry is not None)

    async def _buffer_transcribed_voice(self, bot: Bot, msg: Message, is_group: bool) -> None:
        """Download an inbound voice message, transcribe it, buffer one line.
        Awaited inline: PTB runs updates sequentially, so order is kept."""
        self._track(bot, msg.chat_id, is_group=is_group, msg=msg)
        duration = msg.voice.duration
        audio: Path | None = None
        text: str | None = None
        try:
            audio = await download_tg_file(
                bot, msg.voice.file_id, self._cfg.data_dir / "media" / "Voices", ".ogg"
            )
        except Exception as e:
            logger.warning("on_voice: download failed (chat=%s): %s", msg.chat_id, e)
        if audio is not None:
            t0 = time.monotonic()
            text = await transcribe(audio, self._cfg.stt_command, self._cfg.stt_timeout)
            status = "failed" if text is None else "success" if text else "empty"
            logger.info(
                "on_voice: stt (chat=%s, dur=%s, latency=%.2fs, %s)",
                msg.chat_id, duration, time.monotonic() - t0, status,
            )
        cmeta = _chat_meta(msg, self._cfg.group_meta_template, self._cfg.private_meta_template)
        caption = (msg.caption or "").strip()
        line = voice_line(duration, text, audio)
        body = f"{caption}\n{line}" if caption else line
        self._buf_for(msg.chat_id, is_group).add(f"{cmeta}{body}" if cmeta else body)

    async def on_reaction(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Private-chat-only: she added/removed/swapped a reaction on some
        message. Turns it into one event line on the private buffer so the
        model decides whether to reply, react back, or stay silent."""
        if self._bot is None:
            self._bot = context.bot
        if not self._cfg.reaction_events:
            return
        mr = update.message_reaction
        if mr is None:
            return
        if mr.chat.type != "private":
            return
        user = mr.user
        if user is None or getattr(user, "is_bot", False):
            return
        if not self._is_owner(user.id):
            return
        msg_id = mr.message_id
        if msg_id in self._thinking_msgs:
            logger.info("reaction on thinking dropped: message_id=%s", msg_id)
            return
        # A reaction reaches the LLM like a message does: bind routing and
        # restart the shell's silence cycle. No msg= — must not touch
        # _last_private_msg_id (that stays the last typed/media message).
        self._track(context.bot, mr.chat.id)
        added, removed = reactions.diff_reactions(mr.old_reaction, mr.new_reaction)
        if not added and not removed:
            return
        if msg_id in self._sent_msgs:
            on, summary = "mine", self._sent_msgs[msg_id]
        elif msg_id in self._private_msgs:
            on, summary = "theirs", self._private_msgs[msg_id]
        else:
            on, summary = "unknown", None
        prefix = _private_prefix(self._cfg.private_meta_template)
        line = reactions.format_reaction_event(prefix, added, removed, on=on, summary=summary)
        self._private_buffer.add(line)
        logger.info("reaction inbound: message_id=%s +%s -%s", msg_id, added, removed)

    async def _send_text_bubble(
        self, bot: Bot, send_kwargs: dict, fallback_kwargs: dict
    ) -> SendOutcome:
        """Send one text bubble with 429 RetryAfter handling and a plain-text
        fallback for BadRequest.

        Returns a SendOutcome: `message` set on success. `transient=True`
        marks a network blip (NetworkError/TimedOut) or a RetryAfter the
        in-line retry gave up on — the caller should queue the rest of the
        turn via the outbox instead of trying the plain-text fallback (it
        only helps a BadRequest, not a dead network). `retry_after` carries
        the RetryAfter hint for that case. Everything else — including a
        BadRequest whose plain-text fallback also fails — is permanent
        (transient=False), dropped exactly as before this feature.

        Never raises: a fallback failure is caught so it cannot kill the turn.
        """

        async def _attempt(kwargs: dict) -> Message | None:
            attempts = max(1, self._cfg.send_retry_max)
            for i in range(attempts):
                try:
                    return await bot.send_message(**kwargs)
                except RetryAfter as e:
                    wait = float(getattr(e, "retry_after", 0)) or 0.0
                    if wait > self._cfg.retry_after_cap_sec or i == attempts - 1:
                        raise
                    await asyncio.sleep(wait + _RETRY_AFTER_MARGIN_SEC)
            return None

        try:
            sent = await _attempt(send_kwargs)
            if sent is not None:
                cid = send_kwargs.get("chat_id")
                if cid is not None:
                    self._mark_outbound(cid)
            return SendOutcome(sent)
        except RetryAfter as e:
            wait = float(getattr(e, "retry_after", 0)) or 0.0
            logger.warning(
                "send_message RetryAfter exhausted (%.1fs) — treating as transient", wait
            )
            return SendOutcome(None, transient=True, retry_after=wait)
        except BadRequest as e:
            if "message_effect_id" in send_kwargs:
                logger.warning(
                    "send_message BadRequest with effect, retrying without effect: %s", e
                )
                retry_kwargs = {k: v for k, v in send_kwargs.items() if k != "message_effect_id"}
                try:
                    sent = await _attempt(retry_kwargs)
                    if sent is not None:
                        cid = retry_kwargs.get("chat_id")
                        if cid is not None:
                            self._mark_outbound(cid)
                    return SendOutcome(sent)
                except RetryAfter as e2:
                    wait = float(getattr(e2, "retry_after", 0)) or 0.0
                    logger.warning(
                        "send_message RetryAfter exhausted after dropping effect (%.1fs) "
                        "— treating as transient", wait,
                    )
                    return SendOutcome(None, transient=True, retry_after=wait)
                except (NetworkError, TimedOut) as e2:
                    logger.warning(
                        "send_message network error after dropping effect, "
                        "treating as transient: %s", e2,
                    )
                    return SendOutcome(None, transient=True)
                except Exception as e2:
                    logger.warning(
                        "send_message failed after dropping effect, trying plain-text fallback: %s",
                        e2,
                    )
            else:
                logger.warning("send_message failed, trying plain-text fallback: %s", e)
        except (NetworkError, TimedOut) as e:
            logger.warning("send_message network error, treating as transient: %s", e)
            return SendOutcome(None, transient=True)
        except Exception as e:
            logger.warning("send_message failed, trying plain-text fallback: %s", e)
        try:
            sent = await _attempt(fallback_kwargs)
            if sent is not None:
                cid = fallback_kwargs.get("chat_id")
                if cid is not None:
                    self._mark_outbound(cid)
            return SendOutcome(sent)
        except Exception as e:
            logger.warning("plain-text fallback send also failed: %s", e)
            return SendOutcome(None)

    def _record_sent(
        self, message_id: int, kind: str, text: str = "", seq: int | None = None
    ) -> None:
        """Remember one message we just sent as a reaction target."""
        self._sent_msgs[message_id] = reactions.outbound_sent_summary(kind, text, seq=seq)
        if kind == "thinking":
            self._thinking_msgs.add(message_id)
        if len(self._sent_msgs) > 300:
            evicted, _ = self._sent_msgs.popitem(last=False)
            self._thinking_msgs.discard(evicted)

    def _record_sent_safe(
        self, message_id: int, kind: str, text: str = "", *, seq: int | None = None
    ) -> None:
        """_record_sent, but a bookkeeping bug must never turn an already
        successful send into a dropped/duplicated one — log and swallow."""
        try:
            self._record_sent(message_id, kind, text, seq=seq)
        except Exception as e:
            logger.warning("post-send bookkeeping failed (%s): %s", kind, e)

    def _record_voice_sent_safe(self, sent: Message, voice_text: str) -> None:
        try:
            self._record_sent(sent.message_id, "voice", voice_text)
            voice_ledger.record(self._voice_ledger_path, sent, voice_text)
        except Exception as e:
            logger.warning("post-send bookkeeping failed (voice): %s", e)

    def _mark_outbound(self, cid: int) -> None:
        """Afterglow timestamp for the mention gate. Same crash-proofing as
        _record_sent_safe — a bookkeeping bug must not retry an already
        delivered bubble."""
        try:
            self._last_outbound[cid] = time.monotonic()
        except Exception as e:
            logger.warning("_last_outbound bookkeeping failed: %s", e)

    async def _send_bubble(
        self,
        bot: Bot,
        chat_id: int,
        bubble: dict,
        reply_to_id: int | None,
        effect_id: str | None,
        *,
        seq: int | None = None,
    ) -> SendOutcome:
        """Send one typed bubble (text/voice/media) exactly as produced by
        split_for_tg_typed or a queued outbox item, recording it via
        _record_sent on success. The sole send path: _deliver_reply only
        ever enqueues, and drain_outbox is the only caller that sends — both
        route every bubble through here.

        `seq` numbers repeat media of the same kind within one reply (passed
        through to _record_sent) — computed once at enqueue time so a
        dropped media bubble still leaves later numbers matching the order
        of the tags in the original reply.
        """
        kind = bubble["kind"]
        if kind == "text":
            send_kwargs = dict(
                chat_id=chat_id, text=gfm_to_tg_html(bubble["text"]), parse_mode="HTML",
            )
            fallback_kwargs = dict(chat_id=chat_id, text=bubble["text"])
            if reply_to_id is not None:
                send_kwargs["reply_to_message_id"] = reply_to_id
                fallback_kwargs["reply_to_message_id"] = reply_to_id
            if effect_id is not None:
                send_kwargs["message_effect_id"] = effect_id
            outcome = await self._send_text_bubble(bot, send_kwargs, fallback_kwargs)
            if outcome.message is not None:
                self._record_sent_safe(outcome.message.message_id, "text", bubble["text"])
            return outcome

        if kind == "voice":
            voice_text = bubble["text"]
            audio_path: str | None = None
            if self._cfg.tts_effective_enabled():
                # Connectivity probe before paying for TTS synthesis (ElevenLabs
                # is metered) — a flaky network must not re-synthesize on every
                # drain tick of a long outage.
                try:
                    await bot.send_chat_action(chat_id=chat_id, action=ChatAction.RECORD_VOICE)
                except RetryAfter as e:
                    wait = float(getattr(e, "retry_after", 0)) or 0.0
                    logger.warning("voice probe: RetryAfter %.1fs, skipping TTS synth", wait)
                    return SendOutcome(None, transient=True, retry_after=wait)
                except (NetworkError, TimedOut) as e:
                    logger.warning("voice probe: network error, skipping TTS synth: %s", e)
                    return SendOutcome(None, transient=True)
                except Exception as e:
                    logger.warning("voice probe: non-network error, trying TTS anyway: %s", e)
                audio_path = await _tts.synthesize(voice_text, self._cfg)
            if audio_path is not None:
                try:
                    sent = await send_media(
                        bot, chat_id, "voice", audio_path,
                        reply_to=reply_to_id,
                        send_retry_max=self._cfg.send_retry_max,
                        retry_after_cap_sec=self._cfg.retry_after_cap_sec,
                        effect_id=effect_id,
                        raise_transient=True,
                    )
                except RetryAfter as e:
                    wait = float(getattr(e, "retry_after", 0)) or 0.0
                    return SendOutcome(None, transient=True, retry_after=wait)
                except (NetworkError, TimedOut):
                    return SendOutcome(None, transient=True)
                finally:
                    try:
                        os.unlink(audio_path)
                    except OSError:
                        pass
                if sent is not None:
                    self._record_voice_sent_safe(sent, voice_text)
                return SendOutcome(sent)
            send_kwargs = dict(chat_id=chat_id, text=voice_text)
            fallback_kwargs = dict(chat_id=chat_id, text=voice_text)
            if reply_to_id is not None:
                send_kwargs["reply_to_message_id"] = reply_to_id
                fallback_kwargs["reply_to_message_id"] = reply_to_id
            if effect_id is not None:
                send_kwargs["message_effect_id"] = effect_id
            outcome = await self._send_text_bubble(bot, send_kwargs, fallback_kwargs)
            if outcome.message is not None:
                self._record_sent_safe(outcome.message.message_id, "voice", voice_text)
            return outcome

        # media: image / gif / video / file / sticker
        try:
            sent = await send_media(
                bot, chat_id, kind, bubble["path"],
                reply_to=reply_to_id,
                send_retry_max=self._cfg.send_retry_max,
                retry_after_cap_sec=self._cfg.retry_after_cap_sec,
                spoiler=bubble.get("spoiler", False),
                effect_id=effect_id,
                raise_transient=True,
            )
        except RetryAfter as e:
            wait = float(getattr(e, "retry_after", 0)) or 0.0
            return SendOutcome(None, transient=True, retry_after=wait)
        except (NetworkError, TimedOut):
            return SendOutcome(None, transient=True)
        if sent is not None:
            self._record_sent_safe(sent.message_id, kind, os.path.basename(bubble["path"]), seq=seq)
        return SendOutcome(sent)

    async def _apply_reactions(
        self,
        bot: Bot,
        chat_id: int,
        trigger_msg_id: int | None,  # or NO_DEFAULT_REACT_TARGET — see loop.py constant
        tags: list[reactions.ReactTag],
    ) -> None:
        """Apply <react> tags extracted from a reply, private chat or group
        (Telegram group/supergroup chat ids are always negative)."""
        is_group = chat_id < 0
        msgs = self._group_msgs.get(chat_id, {}) if is_group else self._private_msgs

        async def _set_one(target: int, emoji: str) -> bool:
            attempts = max(1, self._cfg.send_retry_max)
            for i in range(attempts):
                try:
                    await bot.set_message_reaction(chat_id, target, [ReactionTypeEmoji(emoji)])
                    return True
                except RetryAfter as e:
                    wait = float(getattr(e, "retry_after", 0)) or 0.0
                    if wait > self._cfg.retry_after_cap_sec or i == attempts - 1:
                        logger.warning(
                            "react: RetryAfter %.1fs setting reaction (chat_id=%s, message_id=%s); giving up",
                            wait, chat_id, target,
                        )
                        return False
                    await asyncio.sleep(wait + _RETRY_AFTER_MARGIN_SEC)
                except Exception as e:
                    logger.warning(
                        "react: set_message_reaction failed (chat_id=%s, message_id=%s, emoji=%s): %s",
                        chat_id, target, emoji, e,
                    )
                    return False
            return False

        if trigger_msg_id is NO_DEFAULT_REACT_TARGET:
            default_id = None  # bare <react> is unresolved below; to="..." still works
        elif trigger_msg_id is not None:
            default_id = trigger_msg_id
        elif is_group:
            default_id = self._last_group_msg_id.get(chat_id)
        else:
            default_id = self._last_private_msg_id
        for pending in reactions.resolve_reaction_targets(
            tags, default_msg_id=default_id, private_msgs=msgs
        ):
            if pending.target is None:
                logger.warning(
                    "react: no target message for tag (to=%r, emoji=%r)",
                    pending.to, pending.emoji,
                )
                continue
            emoji = reactions.normalize_emoji(pending.emoji)
            if emoji is None:
                logger.warning("react: emoji not in whitelist (emoji=%r)", pending.emoji)
                continue
            if await _set_one(pending.target, emoji):
                logger.info("react: set %s on message %s (chat_id=%s)", emoji, pending.target, chat_id)

    def _set_inflight(self, chat_id: int, body: str) -> None:
        """Persist an in-flight marker before handing the turn to the provider."""
        self._state.inflight = {
            "chat_id": chat_id,
            "body_preview": body[:120],
            "ts": time.time(),
            "session_id": self._state.session_id,
        }
        self._persist_state()

    def _clear_inflight(self) -> None:
        """Persist cleared in-flight marker after successful delivery or abandon."""
        if self._state.inflight is not None:
            self._state.inflight = None
            self._persist_state()

    async def _flush_one(self, bot, chat_id: int, buf: InboundBuffer) -> None:
        """Flush one ready buffer to the given chat_id.  Routing is fully
        determined by which buffer fired and its associated chat_id — the
        global _group_reply_chat_id flag is no longer used (bugs 1, 2, 4)."""
        body = buf.flush()
        if not body:
            return
        # Snapshot now: a default-target <react> in this turn's reply must
        # land on the last message of THIS batch, even if a new one arrives
        # (updating the pointer below) while the turn is running. Unchanged
        # since this origin's last flush -> no new user message in this
        # batch (e.g. only a reaction event): no default target, so a bare
        # <react> must not land on an old message.
        if buf is self._private_buffer:
            trigger_msg_id = self._last_private_msg_id
            if trigger_msg_id == self._last_flushed_private_id:
                trigger_msg_id = NO_DEFAULT_REACT_TARGET
            self._last_flushed_private_id = self._last_private_msg_id
        else:
            last_group_id = self._last_group_msg_id.get(chat_id)
            trigger_msg_id = last_group_id
            if trigger_msg_id == self._last_flushed_group_id.get(chat_id):
                trigger_msg_id = NO_DEFAULT_REACT_TARGET
            self._last_flushed_group_id[chat_id] = last_group_id

        logger.info("flush: %r", body[:120])
        typing = TypingAction(bot, chat_id)

        self._notice_defer += 1
        try:
            async with self._lock:
                try:
                    response = thinking = None
                    for attempt in range(2):
                        try:
                            self.ensure_provider()
                            assert self._provider is not None
                            typing.start()
                            # Persist marker before send so a crash after send
                            # but before delivery is detectable on next boot.
                            # body itself stays clean (used for body_preview,
                            # the flush log above, and buf.prepend below) —
                            # the model note is prepended only to what the
                            # provider actually receives, and the chat is
                            # forgotten only once that send has gone through.
                            self._set_inflight(chat_id, body)
                            noted = chat_id in self._outbox_note_chats
                            send_body = f"{_OUTBOX_MODEL_NOTE}\n{body}" if noted else body
                            await asyncio.to_thread(self._provider.send, send_body)
                            if noted:
                                self._outbox_note_chats.discard(chat_id)
                            response, thinking = await self._stream_response(bot, chat_id, typing)
                            if self._provider and self._provider.session_id:
                                if self._state.session_id != self._provider.session_id:
                                    self._state.session_id = self._provider.session_id
                                    self._persist_state()
                            break
                        except ProviderDeadError as e:
                            if self._user_initiated_close:
                                self._user_initiated_close = False
                                self._clear_inflight()
                                return
                            logger.error("provider error (attempt %d/2): %s", attempt + 1, e)
                            self._respawn()
                            if self._death_count >= _MAX_CONSECUTIVE_DEATHS:
                                logger.error("provider gave up after %d consecutive deaths", self._death_count)
                                self._provider = None
                                self._clear_inflight()
                                await self._send_provider_notice(bot, chat_id, "provider.gave_up")
                                return
                            if attempt == 0:
                                continue
                            # Second failure: hand back to the SAME origin buffer
                            # so the retry routes back to the correct chat_id (bug 4).
                            buf.prepend(body)
                            self._clear_inflight()
                            await self._send_provider_notice(bot, chat_id, "provider.restarting")
                            return
                except Exception as e:
                    logger.error("unexpected error: %s", e)
                    self._clear_inflight()
                    await bot.send_message(chat_id=chat_id, text=messages.t("bridge.error", self._state.voice_style))
                    return
                finally:
                    typing.stop()

            if self._provider is not None and getattr(
                self._provider, "turn_output_capped", False
            ):
                await self._send_provider_notice(bot, chat_id, "provider.turn_capped")

            await self._deliver_reply(
                bot, chat_id, response, thinking,
                trigger_msg_id=trigger_msg_id, on_durable=self._clear_inflight,
            )
            self._clear_inflight()
        finally:
            self._notice_defer -= 1
            await self._flush_notices(bot, chat_id)
        await self._shell_after_turn()

    async def check_flush(self, context: ContextTypes.DEFAULT_TYPE) -> None:
        if self._bot is None:
            self._bot = context.bot
        bot = self._bot or context.bot

        # Flush private buffer first.
        if self._private_buffer.ready() and self._pending_chat_id is not None:
            await self._flush_one(bot, self._pending_chat_id, self._private_buffer)

        # Flush any ready group buffers independently.
        for group_chat_id, gbuf in list(self._group_buffers.items()):
            if gbuf.ready():
                await self._flush_one(bot, group_chat_id, gbuf)

    async def _shell_after_turn(self) -> None:
        """Hand a completed turn to the cortex shell host (token ledger + fuse).
        No-op for a plain relay resident; never raises into the turn path."""
        if self._shell is None:
            return
        try:
            await self._shell.after_turn()
        except Exception as e:  # noqa: BLE001 — shell bookkeeping is best-effort
            logger.warning("shell after_turn failed: %s", e)

    async def feed_turn(self, body: str) -> bool:
        """Feed one machine turn (note / fuse prompt) into the resident session
        and ship its reply to tg like any other turn — free-round replies are
        never held. Returns False when there is no chat target or the provider
        could not take the turn."""
        bot, chat_id = self._outbound_target()
        if bot is None or chat_id is None:
            logger.warning("feed_turn: no chat target — round skipped")
            return False
        typing = TypingAction(bot, chat_id)
        self._notice_defer += 1
        try:
            async with self._lock:
                try:
                    self.ensure_provider()
                    if self._provider is None:
                        logger.warning("feed_turn: no provider — round skipped")
                        return False
                    typing.start()
                    await asyncio.to_thread(self._provider.send, body)
                    response, thinking = await self._stream_response(bot, chat_id, typing)
                except Exception as e:
                    logger.warning("feed_turn failed: %s", e)
                    return False
                finally:
                    typing.stop()
            await self._deliver_reply(bot, chat_id, response, thinking)
            return True
        finally:
            self._notice_defer -= 1
            await self._flush_notices(bot, chat_id)

    def shell_respawn(self) -> None:
        """Drop the resident session and spawn a fresh one (fuse). Queued user
        messages stay on the InboundBuffer and land in the new session."""
        self._state.session_id = None
        self._session_created_at = None
        if self._sessions is not None:
            for cid in list(self._sessions.snapshot()):
                self._sessions.forget(cid)
        self._persist_state()
        self._swap_provider(None, None)
        logger.info("shell respawn: fresh session")
        # Schedule a silent warmup turn so the new session's system{init} is
        # received and its session_id is persisted before any potential restart.
        # This closes the gap where a bridge crash between respawn and first
        # feed_turn would leave state.session_id=null, causing the next boot to
        # spawn a third orphaned window.  The task runs after the current
        # coroutine yields; no-ops if there is no chat target yet.
        try:
            loop = asyncio.get_event_loop()
            if loop.is_running():
                loop.create_task(self._warmup_session())
        except RuntimeError:
            pass

    async def _warmup_session(self) -> None:
        """Fire one silent turn to force the new session's system{init} through
        the init-handling path, persisting the session_id to bridge_state.json
        and sessions.json before any potential bridge restart.

        The body instructs silence so the response is stripped before delivery.
        If the turn cannot be fed (no chat target yet), it is skipped — the
        first real inbound message will bring the init event with it."""
        body = (
            "[system:warmup] Session initialized. "
            "Reply with only <!-- silent --> — do not send anything visible."
        )
        delivered = await self.feed_turn(body)
        if delivered:
            logger.info("session warmup: session_id=%s persisted", self._state.session_id)
        else:
            logger.warning("session warmup: no chat target — skipped")

    async def shell_rotate(self, wake: float | None = None) -> None:
        """lie_down(rotate=True) from the shell: let any in-flight turn finish,
        then drop the session for a fresh one. The lock is what the fuse path
        gets for free by respawning after its turn — a rotate kick can land
        mid-turn. This is the truthful rotation signal (a rotate tool_use
        alone can be denied by a marrow hook) — send the 🌙 notice here, and
        carry the booked wake (`wake`, epoch seconds) when there is one. A
        rotation a transfer asked for is already covered by the 🔄 receipt:
        one action, one receipt."""
        async with self._lock:
            self.shell_respawn()
        transfer_owned = self._transfer_rotate_pending
        self._transfer_rotate_pending = False
        if transfer_owned:
            return
        bot, chat_id = self._outbound_target()
        if bot is None or chat_id is None:
            return
        mins = 0
        if wake is not None:
            mins = round((wake - datetime.now(self._tz).timestamp()) / 60)
        if mins <= 0:
            text = messages.t("shell.rotated", self._state.voice_style)
        else:
            text = messages.t(
                "shell.rotated_wake", self._state.voice_style, min=mins,
                time=datetime.fromtimestamp(wake, self._tz).strftime("%H:%M"))
        await self._emit_notice(bot, chat_id, text)


    async def _translate_thinking_in_place(
        self, bot: Bot, chat_id: int, sent_ids: list[int], thinking: str
    ) -> None:
        """Background task: translate `thinking` and edit the already-sent
        bubbles (sent_ids) in place. Runs after the reply was delivered, so
        a slow translator subprocess never delays the turn. None-translation
        leaves the English bubbles untouched."""
        start = time.monotonic()
        target = self._cfg.thinking_translate_to
        cmd = default_translate_cmd(
            self._cfg.cc_path, self._cfg.thinking_translate_model,
            self._cfg.thinking_translate_system_prompt,
        )
        translated = await translate(
            thinking, target, cmd, timeout=self._cfg.thinking_translate_timeout
        )
        if translated is None:
            return
        new_bubbles = pack_for_tg(translated)
        n = len(new_bubbles)
        shared = min(len(sent_ids), n)
        for i in range(shared):
            prefix = "\U0001f4ad\n" if n == 1 else f"\U0001f4ad ({i + 1}/{n})\n"
            html = _think_html(prefix, new_bubbles[i])
            try:
                await bot.edit_message_text(
                    chat_id=chat_id, message_id=sent_ids[i], text=html, parse_mode="HTML"
                )
                self._record_sent(sent_ids[i], "thinking", new_bubbles[i])
            except Exception as e:
                logger.warning("thinking edit failed (bubble %d/%d): %s", i + 1, n, e)
        for extra_id in sent_ids[shared:]:
            try:
                await bot.delete_message(chat_id=chat_id, message_id=extra_id)
                self._sent_msgs.pop(extra_id, None)
                self._thinking_msgs.discard(extra_id)
            except Exception as e:
                logger.warning("thinking delete failed (message_id %s): %s", extra_id, e)
        for i in range(shared, n):
            prefix = f"\U0001f4ad ({i + 1}/{n})\n"
            html = _think_html(prefix, new_bubbles[i])
            try:
                msg = await bot.send_message(chat_id=chat_id, text=html, parse_mode="HTML")
                self._record_sent(msg.message_id, "thinking", new_bubbles[i])
            except Exception as e:
                logger.warning("thinking send failed (bubble %d/%d): %s", i + 1, n, e)
        logger.info(
            "thinking translated in place in %.1fs (%d -> %d bubble(s))",
            time.monotonic() - start, len(sent_ids), n,
        )

    def _note_outbox_transient_failure(self, now: float, retry_after: float | None) -> None:
        """Backoff bookkeeping for a transient failure hit while draining:
        exponential outbox_retry_base_sec * 2**(failures-1), capped at
        outbox_retry_cap_sec, extended to at least a RetryAfter hint."""
        self._outbox_failures += 1
        backoff = min(
            self._cfg.outbox_retry_cap_sec,
            self._cfg.outbox_retry_base_sec * (2 ** (self._outbox_failures - 1)),
        )
        wait = max(backoff, retry_after or 0.0)
        self._outbox_next_attempt_at = now + wait
        logger.warning(
            "outbox: transient failure #%d, next attempt in %.0fs",
            self._outbox_failures, wait,
        )

    async def _drain_outbox_locked(self, bot: Bot) -> None:
        """Send queued items head-first until empty or a transient failure.
        Caller must hold _send_lock. Shared by the drain_outbox job (which
        checks backoff before calling) and _deliver_reply (which calls this
        unconditionally, ignoring backoff — once before sending anything new,
        once after enqueueing it).

        Reads the clock fresh for each decision (cap sweep, and again at a
        transient failure) rather than once at entry — a drain can run long
        (several network round-trips), so a stale reading would under-shoot
        next_attempt_at."""
        drain_started_at = self._clock()
        self._outbox.enforce_caps(drain_started_at)
        delivered = 0
        late_delivered = False
        oldest_late_queued_at: float | None = None
        while True:
            item = self._outbox.peek()
            if item is None:
                break
            try:
                outcome = await self._send_bubble(
                    bot, item["chat_id"], item["bubble"], item["reply_to"],
                    item.get("effect_id"), seq=item.get("seq"),
                )
            except asyncio.CancelledError:
                raise  # shutdown — must not be swallowed as a poison pill
            except Exception as e:
                # Unknown failure — we can't tell whether Telegram already
                # accepted it. Retrying risks an endless duplicate-send loop
                # (the 5s job would hit the same bug every tick); dropping is
                # bounded. Pop silently (Outbox doesn't know why) and alert
                # here instead.
                kind = item["bubble"].get("kind", "?")
                logger.exception(
                    "outbox: unexpected error sending queued %s bubble — dropping", kind,
                )
                self._outbox.pop_sent()
                if self._alerts is not None:
                    try:
                        self._alerts.write(
                            "warn", "tg_outbox_dropped",
                            f"dropped queued {kind} bubble: unexpected error: {type(e).__name__}",
                            source="drain_outbox", fingerprint="tg.outbox_dropped",
                        )
                    except Exception as ae:
                        logger.warning("alerts.write failed: %s", ae)
                continue
            if outcome.message is not None:
                self._outbox.pop_sent()
                delivered += 1
                if drain_started_at - item["queued_at"] > _OUTBOX_LATE_SEC:
                    late_delivered = True
                    if oldest_late_queued_at is None or item["queued_at"] < oldest_late_queued_at:
                        oldest_late_queued_at = item["queued_at"]
                await asyncio.sleep(_SEND_GAP_SEC)
                continue
            if outcome.transient:
                now = self._clock()
                self._note_outbox_transient_failure(now, outcome.retry_after)
                for cid in self._outbox.chat_ids():
                    self._outbox_note_chats.add(cid)
                return
            # Permanent failure: drop and keep going (no more stop-the-turn —
            # this is draining a backlog, not a single live reply).
            kind = item["bubble"].get("kind", "?")
            if kind == "text":
                logger.warning(
                    "send_message failed for queued text bubble — dropping"
                )
                if self._alerts is not None:
                    try:
                        self._alerts.write(
                            "warn", "tg_send_rejected",
                            "queued text bubble permanently failed and was dropped",
                            source="drain_outbox", fingerprint="tg.send_rejected",
                        )
                    except Exception as ae:
                        logger.warning("alerts.write failed: %s", ae)
            else:
                logger.warning(
                    "send_media failed for queued bubble (%s) — continuing", kind
                )
            self._outbox.pop_sent()
        if late_delivered:
            age = drain_started_at - (
                oldest_late_queued_at if oldest_late_queued_at is not None else drain_started_at
            )
            logger.info(
                "outbox drained: %d bubble(s) delivered late (oldest queued %ds ago)",
                delivered, int(age),
            )
        self._outbox_failures = 0
        self._outbox_next_attempt_at = 0.0

    async def drain_outbox(self, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Job (~5s tick): resume a queued backlog once the network recovers
        and the backoff window has passed. No-op with nothing queued, no bot
        attached yet, or still inside the backoff wait."""
        if self._bot is None:
            self._bot = context.bot
        if self._bot is None or not len(self._outbox):
            return
        now = self._clock()
        if now < self._outbox_next_attempt_at:
            return
        async with self._send_lock:
            await self._drain_outbox_locked(self._bot)

    async def _deliver_reply(
        self, bot: Bot, chat_id: int, response: str, thinking: str,
        trigger_msg_id: int | None = None,  # or NO_DEFAULT_REACT_TARGET
        on_durable: Callable[[], None] | None = None,
    ) -> None:
        """Send one completed turn (thinking blockquote + quote-tag resolution
        + split + outbox). Shared by the solicited reply path and unsolicited
        (background-task) turns so both deliver identically.

        Single delivery path: every bubble is durably enqueued (one persist)
        BEFORE any send is attempted, then drained immediately unless an
        older backlog is already stuck. This removes the live-send/queue
        split that let a crash between "sent" and `_clear_inflight` cause a
        transcript-recovered resend of content already sent or queued —
        `on_durable` fires right after the enqueue persists, before any send,
        so the marker clears as soon as the turn is safe on disk.
        `_flush_one` passes its `_clear_inflight` (and still calls it again
        after this returns — idempotent). Unsolicited turns (_stream_response,
        the idle listener) and feed_turn pass nothing: they must never clear
        the solicited turn's own marker.

        `trigger_msg_id`: default <react> target, snapshotted by the caller
        right after its inbound batch was taken. None (every caller except
        _flush_one) falls back to the live last-message pointer for chat_id
        (private or group). NO_DEFAULT_REACT_TARGET (_flush_one only): the
        batch had no new user message — a bare <react> is unresolved;
        to="..." still works."""
        if not response and not thinking:
            return
        async with self._send_lock:
            # HTML-comment silence protocol: strip all <!-- ... --> before delivering.
            response = strip_html_comments(response)

            # <react> tags: stripped after silence-comments, before <quote>.
            response, react_tags = reactions.extract_react_tags(response)

            # <effect> tag: private chat only, lands on the first outgoing reply
            # bubble below (thinking bubbles never carry it). Only the first tag
            # is used; extras are dropped with a warning.
            response, effect_tags = effects.extract_effect_tags(response)
            effect_id: str | None = None
            if effect_tags:
                if len(effect_tags) > 1:
                    logger.warning(
                        "effect: reply had %d <effect> tags, using the first", len(effect_tags)
                    )
                raw_emoji = effect_tags[0]
                if chat_id < 0:
                    logger.info(
                        "effect: dropped <effect>%s</effect> in group reply (private chat only)",
                        raw_emoji,
                    )
                else:
                    effect_id = effects.effect_id_for(raw_emoji)
                    if effect_id is None:
                        logger.warning("effect: emoji not in whitelist (emoji=%r)", raw_emoji)

            # Drain any existing backlog FIRST — before reactions/thinking/
            # anything new ships — so a new thinking bubble can never land
            # ahead of older queued text, and this turn's own bubbles below
            # queue behind it instead of racing ahead of older ones.
            await self._drain_outbox_locked(bot)
            backlog = len(self._outbox) > 0

            if react_tags:
                await self._apply_reactions(bot, chat_id, trigger_msg_id, react_tags)

            # Thinking bubble: send before the early-return so silent turns still
            # show it — unless an older backlog is stuck, in which case a fresh
            # thinking bubble would visibly land ahead of it.
            if thinking and self._state.thinking_on:
                if chat_id in self._cfg.thinking_skip_chat_ids:
                    logger.info("thinking skipped: chat %s in thinking_skip_chat_ids", chat_id)
                elif backlog:
                    logger.info("thinking skipped: outbox backlog")
                else:
                    think_bubbles = pack_for_tg(thinking)
                    n = len(think_bubbles)
                    sent_ids: list[int] = []
                    for i, bubble_text in enumerate(think_bubbles, start=1):
                        prefix = "\U0001f4ad\n" if n == 1 else f"\U0001f4ad ({i}/{n})\n"
                        think_html = _think_html(prefix, bubble_text)
                        try:
                            msg = await bot.send_message(
                                chat_id=chat_id, text=think_html, parse_mode="HTML"
                            )
                            sent_ids.append(msg.message_id)
                            self._record_sent(msg.message_id, "thinking", bubble_text)
                        except Exception as e:
                            logger.warning("thinking send failed (bubble %d/%d): %s", i, n, e)
                            break
                    target = self._cfg.thinking_translate_to
                    if sent_ids and target and needs_translation(thinking, target):
                        task = asyncio.create_task(
                            self._translate_thinking_in_place(bot, chat_id, sent_ids, thinking)
                        )
                        self._bg_tasks.add(task)
                        task.add_done_callback(self._bg_tasks.discard)

            if not response:
                if effect_tags:
                    logger.info("effect: reply was <effect> tag(s) only, nothing to send")
                if on_durable is not None:
                    on_durable()
                return

            reply_to_id = None
            quote_match = re.search(r"<quote>(.*?)</quote>", response, re.DOTALL)
            if quote_match:
                fragment = quote_match.group(1).strip()
                response = (
                    response[: quote_match.start()] + response[quote_match.end() :]
                ).strip()
                for msg_id, msg_text in reversed(self._msg_id_cache.items()):
                    if fragment.lower() in msg_text.lower():
                        reply_to_id = msg_id
                        break

            bubbles = split_for_tg_typed(response)
            total = len(bubbles)

            # Enqueue the whole reply in one batch, one persist — durable
            # before any send is attempted. effect_id/reply_to land on the
            # first bubble only (one-shot, matching a live send); seq numbers
            # repeat media of the same kind, computed here (not at drain
            # time) so a later-dropped media bubble still leaves subsequent
            # numbers matching the order of the tags in the reply.
            media_seq: collections.Counter[str] = collections.Counter()
            items: list[dict] = []
            for idx, bubble in enumerate(bubbles):
                seq = None
                if bubble["kind"] not in ("text", "voice"):
                    media_seq[bubble["kind"]] += 1
                    seq = media_seq[bubble["kind"]]
                items.append({
                    "chat_id": chat_id,
                    "bubble": bubble,
                    "reply_to": reply_to_id if idx == 0 else None,
                    "effect_id": effect_id if idx == 0 else None,
                    "seq": seq,
                })
            persisted = self._outbox.enqueue_batch(items)
            if backlog:
                self._outbox_note_chats.add(chat_id)

            if not persisted:
                # Disk full/unwritable: the batch is only in memory. Do NOT
                # clear the inflight marker — if we crash before actually
                # delivering, boot recovery must still have a reason to try
                # the transcript fallback. Keep going and deliver from
                # memory; the caller's own _clear_inflight() after this
                # returns normally still fires, as before this feature.
                logger.warning("outbox persist failed — keeping inflight marker")
            elif on_durable is not None:
                on_durable()

            if backlog:
                logger.warning(
                    "reply queued: %d bubble(s) behind an existing backlog", total,
                )
                return

            await self._drain_outbox_locked(bot)
            if len(self._outbox):
                logger.warning(
                    "reply queued: %d bubble(s) after network failure", total,
                )
                return

            logger.info("reply delivered: %d bubble(s)", total)
            task = asyncio.create_task(
                _bark.push(self._cfg, self._cfg.assistant_name, response)
            )
            # Keep a strong reference so the task is not GC'd mid-flight (bug 9).
            self._bg_tasks.add(task)
            task.add_done_callback(self._bg_tasks.discard)
