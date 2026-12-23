"""Minimal TOML config loader for synapse-wx."""

from __future__ import annotations

import logging
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from synapse_core.hooks.visible_reply_guard import DEFAULT_REPLY_GUARD_NUDGE
from synapse_core.translate import DEFAULT_SYSTEM_PROMPT

logger = logging.getLogger(__name__)

DEFAULT_CONFIG_PATH = Path.home() / ".config" / "synapse-wx" / "config.toml"

# Default cwd cc subprocess spawns in. Aligns wx + cli project_slug so cli's
# native /resume picker sees wx sessions. Overridden by config.cc_cwd if set.
DEFAULT_CC_CWD = str(Path.home())


@dataclass
class Config:
    poll_interval_sec: float = 1.0
    # Spacing between outbound reply bubbles. Wider gap avoids tripping the
    # iLink rate limit (ret=-2) on multi-bubble turns.
    bubble_gap_sec: float = 0.8
    # Outbound edge bubble cap: adjacent text bubbles are merged before the
    # send loop until the turn fits within this many bubbles. Main defense
    # against the iLink ~10-per-minute count quota (ret=-2).
    bubble_cap: int = 10
    # On a business rejection (ret!=0), wait this long for the quota window to
    # roll over, then retry the chunk once. Replaces the old exponential
    # backoff (useless against a minute-scale count quota).
    quota_wait_sec: float = 65.0
    target_wxid: str = ""
    marrow_repo_cmd: str = ""
    cc_path: str = "claude"  # claude binary/command for provider spawn + translate
    cc_cwd: str = ""  # cwd cc subprocess spawns in; empty = $HOME
    # Thinking-bubble translation ([provider] section). Empty target = off.
    thinking_translate_to: str = ""
    thinking_translate_model: str = "claude-haiku-4-5-20251001"
    thinking_translate_system_prompt: str = DEFAULT_SYSTEM_PROMPT
    thinking_translate_timeout: float = 120.0
    # Files whose contents REPLACE cc's default system prompt (concatenated
    # in order, bridge protocol prompts appended after). Empty = unchanged.
    system_prompt_files: list[str] = field(default_factory=list)
    user_name: str = ""  # [persona] display name for injected signal text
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
    # delivered within one lock-hold raises a bridge_turn_storm alert. 0 disables.
    unsolicited_storm_cap: int = 5
    # B1 sessions table. Empty = bridge runs without marrow session persistence
    # (no row written, /resume falls back to jsonl grep). Format strings get
    # {sid}, {model}, {channel} substituted.
    session_record_command: str = (
        "mw add-session --sid {sid} --model {model} --channel {channel} --effort {effort}"
    )
    session_get_model_command: str = "mw get-session-model --sid {sid}"
    # B6 recent-session picker for /resume (empty arg).
    session_list_recent_command: str = "mw list-recent-sessions --limit 10"
    # cwd resolver: prints the cwd for a sid, or empty line if unknown.
    session_cwd_command: str = "mw get-session-cwd --sid {sid}"
    # effort resolver: prints the stored effort for a sid, or empty on miss.
    session_get_effort_command: str = "mw get-session-effort --sid {sid}"
    # created_at resolver: prints ISO timestamp for a sid, or empty on miss.
    session_created_command: str = "mw get-session-created --sid {sid}"
    # B1: model /clear lands on (canonical id, "[1m]" suffix kept). Empty =
    # no fixed default — /clear follows whatever model the session was
    # already on (registry.py falls back to `state.model`).
    clear_default_model: str = ""
    # cc transcript dir for /resume jsonl fallback (and B7 history replay).
    cc_projects_dir: str = ""  # empty → ~/.claude/projects
    # B8: marrow.db path for the mm- / mm+ audit_log writer. Empty = bridge
    # runs without marrow audit integration (mm- / mm+ become silent no-ops on
    # the marrow side; the reply still goes to WeChat so the user knows it was
    # received).
    marrow_db_path: str = "~/.config/marrow/marrow.db"
    # PLAN 2c typing-event hunt: dump raw getupdates payloads until this local
    # date (inclusive, "YYYY-MM-DD"). Empty = off. Auto-expires after the date.
    raw_poll_log_until: str = ""

    # Empty = follow the OS timezone; set an IANA name to pin it.
    timezone: str = ""

    # iCloud outbox for outbound files exceeding the CDN ceiling (C1 fallback).
    icloud_outbox: str = "~/Documents/CC-Drop"

    # /cwd presets from [cwd_presets] — display name -> absolute path
    cwd_presets: dict | None = None
    # Ack string overrides from [ack_overrides] — key -> {style -> template}
    ack_overrides: dict | None = None

    # /cwd presets from [cwd_presets] — key (digit) -> path
    cwd_presets: dict = field(default_factory=dict)

    # Qidu book parser (empty api_base = disabled)
    qidu_api_base: str = ""
    qidu_token: str = ""
    qidu_poll_interval: float = 10.0
    qidu_max_concurrent: int = 2
    qidu_extract_script: str = "~/workshop/qidu/local/extract_book.py"
    qidu_signal_poll_interval: float = 5.0
    qidu_notebook_dir: str = ""

    # Android relay backend ([android] section) — replaces the iLink client
    # with an HTTP server the phone (AutoJs6) talks to. Empty token/disabled =
    # normal iLink bridge.
    android_enabled: bool = False
    android_listen: str = "0.0.0.0"
    android_port: int = 8791
    android_token: str = ""
    # Notification title allowlist. Empty = accept all (incl. 微信团队 /
    # 微信支付 system notifications, which would otherwise start a turn).
    android_allow_chats: list[str] = field(default_factory=list)


def load_config(path: Path | None = None) -> Config:
    """Load config.toml; return defaults if absent or malformed."""
    p = Path(path) if path is not None else DEFAULT_CONFIG_PATH
    if not p.is_file():
        return Config()
    try:
        raw = p.read_bytes()
        data = tomllib.loads(raw.decode("utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as e:
        logger.warning("config load failed (%s); using defaults", e)
        return Config()
    cfg = Config()
    loop = data.get("loop") or {}
    if isinstance(loop, dict) and "poll_interval_sec" in loop:
        val = loop["poll_interval_sec"]
        if isinstance(val, (int, float)) and val > 0:
            cfg.poll_interval_sec = float(val)
    if isinstance(loop, dict) and "bubble_gap_sec" in loop:
        val = loop["bubble_gap_sec"]
        if isinstance(val, (int, float)) and val >= 0:
            cfg.bubble_gap_sec = float(val)
    if isinstance(loop, dict) and "bubble_cap" in loop:
        val = loop["bubble_cap"]
        if isinstance(val, int) and val >= 1:
            cfg.bubble_cap = val
    send = data.get("send") or {}
    if isinstance(send, dict):
        if "quota_wait_sec" in send:
            val = send["quota_wait_sec"]
            if isinstance(val, (int, float)) and val >= 0:
                cfg.quota_wait_sec = float(val)
    user = data.get("user") or {}
    if isinstance(user, dict) and "target_wxid" in user:
        val = user["target_wxid"]
        if isinstance(val, str):
            cfg.target_wxid = val
    alerts = data.get("alerts") or {}
    if isinstance(alerts, dict) and "marrow_repo_cmd" in alerts:
        val = alerts["marrow_repo_cmd"]
        if isinstance(val, str):
            cfg.marrow_repo_cmd = val
    debug = data.get("debug") or {}
    if isinstance(debug, dict) and "raw_poll_log_until" in debug:
        val = debug["raw_poll_log_until"]
        if isinstance(val, str):
            cfg.raw_poll_log_until = val
    persona = data.get("persona") or {}
    if isinstance(persona, dict) and "user_name" in persona:
        val = persona["user_name"]
        if isinstance(val, str):
            cfg.user_name = val
    core = data.get("core") or {}
    if isinstance(core, dict) and isinstance(core.get("timezone"), str):
        cfg.timezone = core["timezone"]
    media = data.get("media") or {}
    if isinstance(media, dict) and isinstance(media.get("icloud_outbox"), str):
        if media["icloud_outbox"].strip():
            cfg.icloud_outbox = media["icloud_outbox"]
    provider = data.get("provider") or {}
    if isinstance(provider, dict) and "cc_cwd" in provider:
        val = provider["cc_cwd"]
        if isinstance(val, str):
            cfg.cc_cwd = val
    if isinstance(provider, dict):
        if isinstance(provider.get("cc_path"), str) and provider["cc_path"]:
            cfg.cc_path = provider["cc_path"]
        if isinstance(provider.get("thinking_translate_to"), str):
            cfg.thinking_translate_to = provider["thinking_translate_to"]
        if (
            isinstance(provider.get("thinking_translate_model"), str)
            and provider["thinking_translate_model"]
        ):
            cfg.thinking_translate_model = provider["thinking_translate_model"]
        if isinstance(provider.get("thinking_translate_system_prompt"), str):
            cfg.thinking_translate_system_prompt = provider["thinking_translate_system_prompt"]
        timeout = provider.get("thinking_translate_timeout")
        if isinstance(timeout, (int, float)) and not isinstance(timeout, bool) and timeout > 0:
            cfg.thinking_translate_timeout = float(timeout)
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
        model = provider.get("default_model")
        if isinstance(model, str) and model:
            cfg.default_model = model
    session = data.get("session") or {}
    if isinstance(session, dict):
        for field_name in (
            "session_record_command",
            "session_get_model_command",
            "session_list_recent_command",
            "session_cwd_command",
            "session_get_effort_command",
            "session_created_command",
            "clear_default_model",
            "cc_projects_dir",
            "marrow_db_path",
        ):
            if field_name in session:
                val = session[field_name]
                if isinstance(val, str):
                    setattr(cfg, field_name, val)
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

    presets = data.get("cwd_presets") or {}
    if isinstance(presets, dict):
        cfg.cwd_presets = {str(k): str(v) for k, v in presets.items() if isinstance(v, str)}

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

    android = data.get("android") or {}
    if isinstance(android, dict):
        if isinstance(android.get("enabled"), bool):
            cfg.android_enabled = android["enabled"]
        if isinstance(android.get("listen"), str) and android["listen"]:
            cfg.android_listen = android["listen"]
        port = android.get("port")
        if isinstance(port, int) and not isinstance(port, bool) and port > 0:
            cfg.android_port = port
        if isinstance(android.get("token"), str):
            cfg.android_token = android["token"]
        allow_chats = android.get("allow_chats")
        if isinstance(allow_chats, list):
            cfg.android_allow_chats = [str(x) for x in allow_chats]

    return cfg
