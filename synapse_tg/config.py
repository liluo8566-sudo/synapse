"""TOML config loader for synapse-tg."""

from __future__ import annotations

import logging
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from synapse_core.hooks.visible_reply_guard import DEFAULT_REPLY_GUARD_NUDGE
from synapse_core.translate import DEFAULT_SYSTEM_PROMPT

logger = logging.getLogger(__name__)

DEFAULT_CONFIG_PATH = Path.home() / ".config" / "synapse-tg" / "config.toml"
DEFAULT_LOG_PATH = Path.home() / ".config" / "marrow" / "logs" / "synapse-tg" / "synapse-tg.log"


@dataclass
class TgConfig:
    bot_token: str = ""
    cc_path: str = "claude"
    data_dir: Path = field(default_factory=lambda: Path.home() / ".config" / "synapse-tg")
    # [storage] log_file — empty falls back to DEFAULT_LOG_PATH. A second bot
    # instance points this at its own file so the two never share a handler.
    log_file: str = ""
    marrow_bridge: bool = False
    cwd: Path | None = None
    # Files whose contents REPLACE cc's default system prompt (concatenated
    # in order, bridge protocol prompts appended after). Empty = unchanged.
    system_prompt_files: list[str] = field(default_factory=list)
    # Seeds BridgeState.model on a bridge that has never been switched. A
    # persisted /model choice wins over it; empty = let cc pick its own.
    default_model: str = ""

    # Provider liveness: seconds of continuous stream silence before the soft
    # liveness check (poll process) and the hard idle kill (stall -> respawn).
    idle_soft_s: float = 60.0
    idle_hard_s: float = 300.0
    # Hard idle threshold used instead of idle_hard_s while a tool_use is
    # awaiting its tool_result (e.g. a long-running MCP tool call).
    tool_idle_hard_s: float = 1800.0
    # /model menu: cc's model list. Seconds to wait for cc's answer, max age of
    # the saved list, and seconds between staleness checks.
    model_catalog_timeout_s: float = 20.0
    model_catalog_max_age_s: float = 21600.0
    model_catalog_check_s: float = 60.0
    # Per-turn OUTPUT token brake: interrupt a runaway turn instead of burning
    # quota. 0 or negative disables.
    turn_output_cap: int = 20000
    # Stop-hook nudge for a turn that ends with nothing visible (see
    # synapse_core.hooks.visible_reply_guard). Empty string = guard off.
    reply_guard_nudge: str = DEFAULT_REPLY_GUARD_NUDGE
    # Storm guard: more than this many unsolicited (background-task) turns
    # delivered within one lock-hold raises a marrow alert. 0 disables.
    unsolicited_storm_cap: int = 5
    user_name: str = "user"
    assistant_name: str = "assistant"

    # Session lifecycle
    cc_projects_dir: str = "~/.claude/projects"

    # Marrow integration (all empty = marrow disabled)
    marrow_db: str = "~/.config/marrow/marrow.db"
    session_record_command: str = ""
    session_get_model_command: str = ""
    session_cwd_command: str = ""
    session_get_effort_command: str = ""
    session_created_command: str = ""
    session_list_recent_command: str = ""

    # Outbound send resilience
    send_retry_max: int = 2
    retry_after_cap_sec: float = 60.0

    # Outbox (queued bubbles surviving a transient send failure). Backoff on
    # a stuck drain: base_sec * 2**(failures-1), capped at cap_sec. Caps
    # bound the on-disk backlog: age in seconds, count in items.
    outbox_retry_base_sec: float = 10.0
    outbox_retry_cap_sec: float = 60.0
    outbox_max_age_sec: float = 86400.0
    outbox_max_items: int = 300

    # HTTPX transport timeouts (seconds) for the PTB Bot. get_updates uses a
    # separate request whose read timeout must stay above the long-poll timeout.
    http_connect_timeout_s: float = 10.0
    http_read_timeout_s: float = 30.0
    http_write_timeout_s: float = 30.0
    http_pool_timeout_s: float = 10.0

    # Target chat for anything the bridge sends on its own initiative.
    chat_id: int | None = None

    # Inbound sender whitelist (by Telegram user id). Empty = accept-all (open
    # door, logged loudly at startup). Explicit allowed_user_ids wins over the
    # chat_id fallback (private chats: chat_id == user_id).
    allowed_user_ids: list = field(default_factory=list)

    # Group chat access. group_ids: Telegram chat ids (negative ints for groups)
    # whose members may reach the bot. Empty = no group access (default).
    # group_mention_keywords: bot responds only when one of these strings
    # appears in the message text/caption (case-insensitive), OR the bot is
    # @-mentioned, OR the message replies to one of the bot's own messages.
    group_ids: list = field(default_factory=list)
    group_mention_keywords: list = field(default_factory=list)
    # Afterglow window (seconds). If the bot sent a message to a group within
    # this many seconds ago, all subsequent messages from that group pass the
    # gate. 0 = disabled (default).
    group_afterglow_sec: float = 0.0
    # Forwarded-message allowlist. If a message is a forward AND its sender's
    # user id is in this list, it passes the gate regardless of keywords.
    group_forward_allow_ids: list = field(default_factory=list)
    # Group ids (also listed in group_ids) where the mention gate is skipped.
    group_open_ids: list = field(default_factory=list)
    # Bot user ids whose group text is buffered as riders: context for the next
    # flush, never a trigger on its own.
    group_rider_bot_ids: list = field(default_factory=list)
    # Rider text starting with any of these (after lstrip) is dropped, not buffered.
    group_rider_skip_prefixes: list = field(default_factory=list)
    # Rider text starting with any of these wakes the assistant like an admitted
    # group message, sharing the group_bot_wake_cap streak. Skip prefixes win.
    group_rider_wake_prefixes: list = field(default_factory=list)
    # Group messages whose whole stripped text equals one of these are dropped
    # for any sender (e.g. another bot's button presses). Exact match, not prefix.
    group_skip_texts: list = field(default_factory=list)
    # Chat ids where the thinking bubble is never sent (the reply still is).
    thinking_skip_chat_ids: list = field(default_factory=list)
    # Group ids where bot senders may wake the assistant. A bot-only streak per
    # chat is capped at group_bot_wake_cap; a human message in the chat resets it.
    group_bot_wake_ids: list = field(default_factory=list)
    group_bot_wake_cap: int = 10

    # Inbound message prefix templates. Supports str.format placeholders.
    # group_meta_template: {title}, {name}, {uid} available.
    # private_meta_template: no placeholders (static string).
    # Empty string = no prefix (default for private).
    group_meta_template: str = "[group:{title} from:{name}({uid})] "
    private_meta_template: str = ""
    # Inbound emoji-reaction events (private chat only): she reacts to a
    # message -> one event line on the private buffer. Outbound <react>
    # tags are unaffected by this flag — they still apply when False.
    reaction_events: bool = True
    # Empty = follow the OS timezone; set an IANA name to pin it.
    timezone: str = ""

    # Cortex shell (T9). Active iff shell_enabled AND shell_id is a member of
    # marrow's [cortex].shells (T7: single source, see shell_active()).
    # shell_enabled=false makes this instance a plain relay regardless of
    # shell_id — required for secondary bot instances, whose default shell_id
    # ("tg") would otherwise claim the primary's socket and ledger. Inactive =
    # no scheduler task, no silence cycle, no MARROW_CORTEX env.
    shell_enabled: bool = True
    shell_id: str = "tg"
    # Ledger shared with marrow (<dir>/<shell>.json) + kick socket. Keep the
    # socket path SHORT: macOS caps an AF_UNIX path at 104 bytes.
    shell_state_dir: str = "~/.config/marrow/state/shells"
    shell_socket: str = "~/.config/marrow/state/shells/tg.sock"
    # Rendered in the 🔄 transfer receipt when the peer shell cannot be read
    # off marrow's [cortex].shells.
    shell_peer_fallback: str = "?"
    # Minutes of user silence before one rendered note turn is fed in.
    # Cross-repo contract: keep in step with cortex's [watchdog].silent_max_min
    # (the cli shell's free-round cycle), also 20.
    shell_idle_min: float = 20.0
    # argv rendering the wakeup note on stdout, e.g.
    # ["/path/cortex/.venv/bin/python", "-m", "cortex.note_render"].
    # Empty = the silence cycle logs and skips every round.
    shell_note_render_cmd: list = field(default_factory=list)
    shell_note_render_timeout_s: float = 20.0
    # Consecutive render failures that raise one alert (a broken renderer
    # silently mutes every autonomous round). 0 = never alert.
    shell_note_render_alert_after: int = 3
    # Machine tag opening a fed turn (must be a marrow [cortex].machine_markers
    # member, else the fed note reads as a real user message).
    shell_note_tag: str = "⏳ [NEW ROUND]"
    # Context occupancy at which the resident is asked to wrap up and is then
    # respawned fresh. 0 disables the fuse.
    shell_fuse_tokens: int = 180000
    shell_fuse_tag: str = "⚙️ [FUSE]"
    shell_fuse_prompt_text: str = (
        "Session context fused. Update handoff before rotate. Add todo if any. "
        "lie_down(rotate=True)"
    )
    # Why a round fired — its own line, right after shell_note_tag. Precedence
    # directed > signal > duty > alarm > idle. {at}/{last} render in
    # [core].timezone.
    shell_source_directed: str = "[source: directed]"
    shell_source_duty: str = "[source: duty]"
    shell_source_alarm: str = "[source: alarm {at}]"
    shell_source_idle: str = "[source: idle · last message {last}]"
    shell_source_idle_unknown: str = "[source: idle]"
    # Appended once to that line when an inbound message cancelled a booked
    # wake before any round of it fired.
    shell_source_cancelled: str = " · cancelled: alarm {at} by message {by}"
    # Visible context broadcast: once occupancy reaches context_notify_start,
    # then again every context_notify_step above it, the chat gets one plain
    # "🗃️ Context <N>k" line. One message per tier per window (watermark in the
    # ledger, cleared on fold). Disable with context_notify = false.
    shell_context_notify: bool = True
    shell_context_notify_start: int = 150000
    shell_context_notify_step: int = 50000
    # Signal ear (T11): tail this file for new lines instead of the resident
    # arming its own Monitor on it (30min cap -> a useless re-arm turn every
    # cycle). Empty = off. expanduser'd at use time, not here.
    shell_signal_log: str = ""
    shell_signal_poll_s: float = 5.0
    shell_signal_max_lines: int = 20
    shell_source_signal: str = "[source: signal]"

    # /cwd presets from [cwd_presets] — display name -> absolute path
    cwd_presets: dict = field(default_factory=dict)

    # Ack string overrides from [ack_overrides] — key -> {style -> template}
    ack_overrides: dict = field(default_factory=dict)

    # Qidu book parser (empty api_base = disabled)
    qidu_api_base: str = ""
    qidu_token: str = ""
    qidu_poll_interval: float = 10.0
    qidu_max_concurrent: int = 2
    qidu_extract_script: str = "~/workshop/qidu/local/extract_book.py"
    qidu_signal_poll_interval: float = 5.0
    qidu_notebook_dir: str = ""

    # Bark push notifications ([bark] section). Disabled unless bark_push_url set.
    bark_push_url: str = ""
    bark_icon: str = ""
    bark_max_chars: int = 150

    # Thinking-bubble translation ([provider] section). Empty target = off.
    thinking_translate_to: str = ""
    thinking_translate_model: str = "claude-haiku-4-5-20251001"
    thinking_translate_system_prompt: str = DEFAULT_SYSTEM_PROMPT
    thinking_translate_timeout: float = 120.0

    # TTS ([tts] section). Effective only when enabled AND api_key AND voice_id are set.
    tts_enabled: bool = False
    tts_api_key: str = ""
    tts_voice_id: str = ""
    tts_model_id: str = "eleven_multilingual_v2"
    tts_output_format: str = "mp3_44100_128"

    # STT ([stt] section). Inbound voice messages are transcribed by running
    # stt_command; effective only when enabled AND a command is set.
    stt_enabled: bool = False
    stt_command: list[str] = field(default_factory=list)
    stt_timeout: float = 30.0

    def tts_effective_enabled(self) -> bool:
        """TTS is active only when enabled AND api_key AND voice_id are all set."""
        return bool(self.tts_enabled and self.tts_api_key and self.tts_voice_id)

    def stt_effective_enabled(self) -> bool:
        """STT is active only when enabled AND a command is configured."""
        return bool(self.stt_enabled and self.stt_command)

    def shell_socket_path(self) -> Path:
        return Path(self.shell_socket).expanduser()

    def marrow_config_dir(self) -> Path:
        """The shared marrow config/state dir (parent of marrow.db). Home of
        config.toml, breaker.json and fuse_events.json — the cross-repo
        protocol files marrow, cortex and this bridge all read."""
        return Path(self.marrow_db).expanduser().parent

    def _cortex_shells(self) -> list[str]:
        """marrow's [cortex].shells, lowercased (T7: single source, resolved
        via marrow_config_dir — same file cortex's shell_enabled() reads).
        Missing/unreadable marrow config or missing key -> empty list."""
        p = self.marrow_config_dir() / "config.toml"
        try:
            if p.is_file():
                data = tomllib.loads(p.read_bytes().decode("utf-8"))
                shells = (data.get("cortex") or {}).get("shells")
                if isinstance(shells, list):
                    return [str(s).strip().lower() for s in shells]
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError, TypeError) as e:
            logger.warning("marrow config read failed (%s) — shell off", e)
        return []

    def reply_guard_skip_prefixes(self) -> list[str]:
        """Literal head of group_meta_template (text before the first `{`).
        Group prompts starting with it are exempt from the reply guard, since
        group chats are silent by design. Empty template = no exemption."""
        head = self.group_meta_template.split("{", 1)[0]
        return [head] if head else []

    def shell_active(self) -> bool:
        """shell_enabled AND `shell_id` listed in marrow's [cortex].shells.
        Unresolvable -> shell off (standalone-synapse fallback)."""
        if not self.shell_enabled:
            return False
        return self.shell_id.strip().lower() in self._cortex_shells()

    def shell_peer(self) -> str:
        """The other cortex shell a transfer from this one lands on. Falls
        back to shell_peer_fallback when [cortex].shells names no other."""
        me = self.shell_id.strip().lower()
        for s in self._cortex_shells():
            if s != me:
                return s
        return self.shell_peer_fallback

    def effective_allowed_user_ids(self) -> list[int]:
        """Whitelist actually enforced: allowed_user_ids if set, else
        [chat_id] if set (private chats: chat_id == user_id), else empty
        (accept-all)."""
        if self.allowed_user_ids:
            return list(self.allowed_user_ids)
        if self.chat_id is not None:
            return [self.chat_id]
        return []


def load_config(path: Path | None = None) -> TgConfig:
    """Load config.toml; return defaults if absent or malformed."""
    p = Path(path) if path is not None else DEFAULT_CONFIG_PATH
    if not p.is_file():
        return TgConfig()
    try:
        data = tomllib.loads(p.read_bytes().decode("utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as e:
        logger.warning("config load failed (%s); using defaults", e)
        return TgConfig()

    cfg = TgConfig()
    bot = data.get("bot") or {}
    if isinstance(bot, dict):
        if isinstance(bot.get("token"), str):
            cfg.bot_token = bot["token"]

    tg = data.get("tg") or {}
    if isinstance(tg, dict):
        cid = tg.get("chat_id")
        if isinstance(cid, int) and not isinstance(cid, bool):
            cfg.chat_id = cid
        aui = tg.get("allowed_user_ids")
        if isinstance(aui, list):
            cfg.allowed_user_ids = [
                x for x in aui if isinstance(x, int) and not isinstance(x, bool)
            ]
        gids = tg.get("group_ids")
        if isinstance(gids, list):
            cfg.group_ids = [
                x for x in gids if isinstance(x, int) and not isinstance(x, bool)
            ]
        gmk = tg.get("group_mention_keywords")
        if isinstance(gmk, list):
            cfg.group_mention_keywords = [
                str(x) for x in gmk if isinstance(x, str)
            ]
        gas = tg.get("group_afterglow_sec")
        if isinstance(gas, (int, float)) and not isinstance(gas, bool) and gas >= 0:
            cfg.group_afterglow_sec = float(gas)
        gfa = tg.get("group_forward_allow_ids")
        if isinstance(gfa, list):
            cfg.group_forward_allow_ids = [
                x for x in gfa if isinstance(x, int) and not isinstance(x, bool)
            ]
        goi = tg.get("group_open_ids")
        if isinstance(goi, list):
            cfg.group_open_ids = [
                x for x in goi if isinstance(x, int) and not isinstance(x, bool)
            ]
        grb = tg.get("group_rider_bot_ids")
        if isinstance(grb, list):
            cfg.group_rider_bot_ids = [
                x for x in grb if isinstance(x, int) and not isinstance(x, bool)
            ]
        grs = tg.get("group_rider_skip_prefixes")
        if isinstance(grs, list):
            cfg.group_rider_skip_prefixes = [
                x for x in grs if isinstance(x, str) and x
            ]
        grw = tg.get("group_rider_wake_prefixes")
        if isinstance(grw, list):
            cfg.group_rider_wake_prefixes = [
                x for x in grw if isinstance(x, str) and x
            ]
        gst = tg.get("group_skip_texts")
        if isinstance(gst, list):
            cfg.group_skip_texts = [
                x for x in gst if isinstance(x, str) and x
            ]
        gbw = tg.get("group_bot_wake_ids")
        if isinstance(gbw, list):
            cfg.group_bot_wake_ids = [
                x for x in gbw if isinstance(x, int) and not isinstance(x, bool)
            ]
        gbc = tg.get("group_bot_wake_cap")
        if isinstance(gbc, int) and not isinstance(gbc, bool) and gbc >= 0:
            cfg.group_bot_wake_cap = gbc
        tsc = tg.get("thinking_skip_chat_ids")
        if isinstance(tsc, list):
            cfg.thinking_skip_chat_ids = [
                x for x in tsc if isinstance(x, int) and not isinstance(x, bool)
            ]
        gmt = tg.get("group_meta_template")
        if isinstance(gmt, str):
            cfg.group_meta_template = gmt
        pmt = tg.get("private_meta_template")
        if isinstance(pmt, str):
            cfg.private_meta_template = pmt
        re_ev = tg.get("reaction_events")
        if isinstance(re_ev, bool):
            cfg.reaction_events = re_ev

    cortex = data.get("cortex") or {}
    if isinstance(cortex, dict):
        if isinstance(cortex.get("shell_enabled"), bool):
            cfg.shell_enabled = cortex["shell_enabled"]
        for key, attr in (
            ("shell_id", "shell_id"),
            ("shell_state_dir", "shell_state_dir"),
            ("shell_socket", "shell_socket"),
            ("shell_note_tag", "shell_note_tag"),
            ("shell_peer_fallback", "shell_peer_fallback"),
            ("fuse_tag", "shell_fuse_tag"),
            ("fuse_prompt_text", "shell_fuse_prompt_text"),
            ("source_directed", "shell_source_directed"),
            ("source_duty", "shell_source_duty"),
            ("source_alarm", "shell_source_alarm"),
            ("source_idle", "shell_source_idle"),
            ("source_idle_unknown", "shell_source_idle_unknown"),
            ("source_cancelled", "shell_source_cancelled"),
            ("source_signal", "shell_source_signal"),
            ("signal_log", "shell_signal_log"),
        ):
            v = cortex.get(key)
            if isinstance(v, str) and v.strip():
                setattr(cfg, attr, v)
        im = cortex.get("shell_idle_min")
        if isinstance(im, (int, float)) and not isinstance(im, bool) and im > 0:
            cfg.shell_idle_min = float(im)
        sp = cortex.get("signal_poll_s")
        if isinstance(sp, (int, float)) and not isinstance(sp, bool) and sp > 0:
            cfg.shell_signal_poll_s = float(sp)
        sm = cortex.get("signal_max_lines")
        if isinstance(sm, int) and not isinstance(sm, bool) and sm > 0:
            cfg.shell_signal_max_lines = sm
        rc = cortex.get("note_render_cmd")
        if isinstance(rc, list):
            cfg.shell_note_render_cmd = [str(x) for x in rc]
        rt = cortex.get("note_render_timeout_s")
        if isinstance(rt, (int, float)) and not isinstance(rt, bool) and rt > 0:
            cfg.shell_note_render_timeout_s = float(rt)
        ra = cortex.get("note_render_alert_after")
        if isinstance(ra, int) and not isinstance(ra, bool) and ra >= 0:
            cfg.shell_note_render_alert_after = ra
        ft = cortex.get("fuse_tokens")
        if isinstance(ft, int) and not isinstance(ft, bool) and ft >= 0:
            cfg.shell_fuse_tokens = ft
        cn = cortex.get("context_notify")
        if isinstance(cn, bool):
            cfg.shell_context_notify = cn
        for key, attr in (("context_notify_start", "shell_context_notify_start"),
                          ("context_notify_step", "shell_context_notify_step")):
            v = cortex.get(key)
            if isinstance(v, int) and not isinstance(v, bool) and v >= 0:
                setattr(cfg, attr, v)

    core = data.get("core") or {}
    if isinstance(core, dict) and isinstance(core.get("timezone"), str):
        cfg.timezone = core["timezone"]

    provider = data.get("provider") or {}
    if isinstance(provider, dict):
        if isinstance(provider.get("cc_path"), str):
            cfg.cc_path = provider["cc_path"]
        if isinstance(provider.get("cwd"), str):
            cfg.cwd = Path(provider["cwd"])
        if isinstance(provider.get("marrow_bridge"), bool):
            cfg.marrow_bridge = provider["marrow_bridge"]
        spf = provider.get("system_prompt_files")
        if isinstance(spf, list):
            cfg.system_prompt_files = [str(x) for x in spf]
        soft = provider.get("idle_soft_s")
        if isinstance(soft, (int, float)) and not isinstance(soft, bool) and soft > 0:
            cfg.idle_soft_s = float(soft)
        hard = provider.get("idle_hard_s")
        if isinstance(hard, (int, float)) and not isinstance(hard, bool) and hard > 0:
            cfg.idle_hard_s = float(hard)
        tool_hard = provider.get("tool_idle_hard_s")
        if (
            isinstance(tool_hard, (int, float))
            and not isinstance(tool_hard, bool)
            and tool_hard > 0
        ):
            cfg.tool_idle_hard_s = float(tool_hard)
        mc_timeout = provider.get("model_catalog_timeout_s")
        if (
            isinstance(mc_timeout, (int, float))
            and not isinstance(mc_timeout, bool)
            and mc_timeout > 0
        ):
            cfg.model_catalog_timeout_s = float(mc_timeout)
        mc_max_age = provider.get("model_catalog_max_age_s")
        if (
            isinstance(mc_max_age, (int, float))
            and not isinstance(mc_max_age, bool)
            and mc_max_age > 0
        ):
            cfg.model_catalog_max_age_s = float(mc_max_age)
        mc_check = provider.get("model_catalog_check_s")
        if (
            isinstance(mc_check, (int, float))
            and not isinstance(mc_check, bool)
            and mc_check > 0
        ):
            cfg.model_catalog_check_s = float(mc_check)
        cap = provider.get("turn_output_cap")
        if isinstance(cap, int) and not isinstance(cap, bool):
            cfg.turn_output_cap = cap
        if isinstance(provider.get("reply_guard_nudge"), str):
            cfg.reply_guard_nudge = provider["reply_guard_nudge"]
        storm = provider.get("unsolicited_storm_cap")
        if isinstance(storm, int) and not isinstance(storm, bool) and storm >= 0:
            cfg.unsolicited_storm_cap = storm
        if isinstance(provider.get("thinking_translate_to"), str):
            cfg.thinking_translate_to = provider["thinking_translate_to"]
        if isinstance(provider.get("thinking_translate_model"), str) and provider["thinking_translate_model"]:
            cfg.thinking_translate_model = provider["thinking_translate_model"]
        if isinstance(provider.get("thinking_translate_system_prompt"), str):
            cfg.thinking_translate_system_prompt = provider["thinking_translate_system_prompt"]
        timeout = provider.get("thinking_translate_timeout")
        if isinstance(timeout, (int, float)) and not isinstance(timeout, bool) and timeout > 0:
            cfg.thinking_translate_timeout = float(timeout)

    storage = data.get("storage") or {}
    if isinstance(storage, dict):
        if isinstance(storage.get("data_dir"), str):
            cfg.data_dir = Path(storage["data_dir"])
        if isinstance(storage.get("log_file"), str):
            cfg.log_file = storage["log_file"]

    provider_model = provider.get("default_model")
    if isinstance(provider_model, str) and provider_model:
        cfg.default_model = provider_model

    persona = data.get("persona") or {}
    if isinstance(persona, dict):
        if isinstance(persona.get("user_name"), str):
            cfg.user_name = persona["user_name"]
        if isinstance(persona.get("assistant_name"), str):
            cfg.assistant_name = persona["assistant_name"]

    marrow = data.get("marrow") or {}
    if isinstance(marrow, dict):
        if isinstance(marrow.get("db"), str):
            cfg.marrow_db = marrow["db"]
        if isinstance(marrow.get("session_record_command"), str):
            cfg.session_record_command = marrow["session_record_command"]
        if isinstance(marrow.get("session_get_model_command"), str):
            cfg.session_get_model_command = marrow["session_get_model_command"]
        if isinstance(marrow.get("session_cwd_command"), str):
            cfg.session_cwd_command = marrow["session_cwd_command"]
        if isinstance(marrow.get("session_get_effort_command"), str):
            cfg.session_get_effort_command = marrow["session_get_effort_command"]
        if isinstance(marrow.get("session_created_command"), str):
            cfg.session_created_command = marrow["session_created_command"]
        if isinstance(marrow.get("session_list_recent_command"), str):
            cfg.session_list_recent_command = marrow["session_list_recent_command"]

    send = data.get("send") or {}
    if isinstance(send, dict):
        if isinstance(send.get("send_retry_max"), int) and not isinstance(send.get("send_retry_max"), bool):
            cfg.send_retry_max = send["send_retry_max"]
        if isinstance(send.get("retry_after_cap_sec"), (int, float)) and not isinstance(send.get("retry_after_cap_sec"), bool):
            cfg.retry_after_cap_sec = float(send["retry_after_cap_sec"])
        for key, attr in (
            ("http_connect_timeout_s", "http_connect_timeout_s"),
            ("http_read_timeout_s", "http_read_timeout_s"),
            ("http_write_timeout_s", "http_write_timeout_s"),
            ("http_pool_timeout_s", "http_pool_timeout_s"),
            ("outbox_retry_base_sec", "outbox_retry_base_sec"),
            ("outbox_retry_cap_sec", "outbox_retry_cap_sec"),
            ("outbox_max_age_sec", "outbox_max_age_sec"),
        ):
            v = send.get(key)
            if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0:
                setattr(cfg, attr, float(v))
        omi = send.get("outbox_max_items")
        if isinstance(omi, int) and not isinstance(omi, bool) and omi > 0:
            cfg.outbox_max_items = omi

    if isinstance(provider.get("cc_projects_dir"), str):
        cfg.cc_projects_dir = provider["cc_projects_dir"]

    presets = data.get("cwd_presets") or {}
    if isinstance(presets, dict):
        cfg.cwd_presets = {str(k): str(v) for k, v in presets.items() if isinstance(v, str)}

    ack = data.get("ack_overrides") or {}
    if isinstance(ack, dict):
        cfg.ack_overrides = {
            str(k): {str(s): str(t) for s, t in v.items() if isinstance(t, str)}
            for k, v in ack.items()
            if isinstance(v, dict)
        }

    qidu = data.get("qidu") or {}
    if isinstance(qidu, dict):
        for fname in ("api_base", "token", "extract_script", "notebook_dir"):
            val = qidu.get(fname)
            if isinstance(val, str):
                setattr(cfg, f"qidu_{fname}", val)
        for fname in ("poll_interval", "signal_poll_interval"):
            val = qidu.get(fname)
            if isinstance(val, (int, float)) and val > 0:
                setattr(cfg, f"qidu_{fname}", float(val))
        for fname in ("max_concurrent",):
            val = qidu.get(fname)
            if isinstance(val, int) and val > 0:
                setattr(cfg, f"qidu_{fname}", val)

    bark = data.get("bark") or {}
    if isinstance(bark, dict):
        for toml_key, attr in (("push_url", "bark_push_url"), ("icon", "bark_icon")):
            val = bark.get(toml_key)
            if isinstance(val, str):
                setattr(cfg, attr, val)
        mc = bark.get("max_chars")
        if isinstance(mc, int) and not isinstance(mc, bool) and mc > 0:
            cfg.bark_max_chars = mc

    tts = data.get("tts") or {}
    if isinstance(tts, dict):
        en = tts.get("enabled")
        if isinstance(en, bool):
            cfg.tts_enabled = en
        for toml_key, attr in (
            ("api_key", "tts_api_key"),
            ("voice_id", "tts_voice_id"),
            ("model_id", "tts_model_id"),
            ("output_format", "tts_output_format"),
        ):
            val = tts.get(toml_key)
            if isinstance(val, str):
                setattr(cfg, attr, val)

    stt = data.get("stt") or {}
    if isinstance(stt, dict):
        en = stt.get("enabled")
        if isinstance(en, bool):
            cfg.stt_enabled = en
        cmd = stt.get("command")
        if isinstance(cmd, list) and all(isinstance(x, str) for x in cmd):
            cfg.stt_command = list(cmd)
        to = stt.get("timeout")
        if isinstance(to, (int, float)) and not isinstance(to, bool) and to > 0:
            cfg.stt_timeout = float(to)

    return cfg
