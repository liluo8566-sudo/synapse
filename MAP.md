# Synapse — MAP

> What's built + where. Code is SoT; this doc locates features without grepping.
> Goals → DESIGN. Commands → COMMANDS.

## 1. System map

```
[tg] TG ──▶ python-telegram-bot (long-poll)  ─┐
[wx] WX ──▶ ILink.poll_messages (HTTP poll)   ─┤
                                                ▼
         InboundBuffer (5s quiet / 10s hold) ──▶ time_anchor ──▶ MainLoop.tick
                                                  Registry (slash/digit/mm±) ─┬─ handler
                                                  forward ──▶ Provider.send ──┘
                                                  cc subprocess (stream-json, MARROW_BRIDGE=1)
[tg] bot.send_* ◀── split_for_tg ◀───────┐
[wx] ILink.send_* ◀── split_for_wechat ◀──┤◀── Provider.recv
                                           └◀── optional TTS pipeline [tg]

Side: SessionTracker ──▶ IdleFireLoop (mid_scan 30min) ──▶ popen mw mid_scan / sessionend_async
[wx]  SleepWake ──▶ pause/resume · HealthGate ──▶ AlertSink
```

Runtimes: bridge (launchd, single process) · cc subprocess (persistent, swap = close+respawn) · marrow mid_scan (30min tick, pre-archive + three-way trigger) · sessionend_async (detached one-shot).

## 2. Core modules (synapse_core/)

- state.py — BridgeState frozen dataclass: sid, model, effort, voice_style, thinking, cwd.
- debounce.py — InboundBuffer: 5s quiet window, hold-word (等/稍等) → 10s sticky.
- anchor.py — time_anchor (gap + timestamp prefix), quote_prefix (80-char cap).
- replay.py — replay last N turns from jsonl for /resume.
- jsonl_edit.py — atomic truncate for /rewind, /regen.
- marrow_session.py — record_session upsert, session_cwd resolve.
- bridge_state_store.py — atomic JSON persist for BridgeState. Includes state.model_resolved: `--model` token → id cc reported in system/init, written by both loops' init handler, read by /clear + /model acks (display only).
- last_active.py — {sid, channel, ts} stamp per prompt.
- health.py — HealthGate: dirty boot detection via boot_ts vs last clean shutdown.
- alerts.py — AlertSink: file-per-alert + optional mw add-alert.
- usage.py — cc /usage scrape for /info display.
- providers/base.py — Provider interface. providers/cc.py — stream-json subprocess. providers/mock.py — test double.
- commands/registry.py — dispatch hub: slash → digit → mm± → forward.
- commands/handlers.py — CommandContext closures (swap/close/forget/respawn/replay/audit).
- commands/messages.py — t(key, style) cn/en ack pairs. Only path for user-facing acks.
- commands/model_menu.py — /model menu (newest opus/fable/sonnet); model_catalog.py asks cc for its list, model_ids.py names/normalises ids.
- commands/marrow_audit.py — mm-/mm+ direct sqlite to marrow.db.
- shell_state.py — per-shell cortex ledger `<state_dir>/<shell>.json` (flock + atomic replace). Protocol shared with marrow/cortex, code never imported across repos. `last_user_ts` = idle basis (machine rounds reset it); `last_real_user_ts` = inbound-message-only presence stamp, read by tg shell.py's idle source line ("last message HH:MM").
- breaker.py — circuit breaker, bridge side (§9.1).
- sessionend/tracker.py — SessionTracker: sessions.json, RLock + atomic write.
- sessionend/idle.py — IdleFireLoop: 30min scan, cross-channel cleanup, mid_scan subprocess spawn, .mid_fired markers.

## 3. Inbound

- Shared: InboundBuffer → time_anchor → channel_marker [channel: xx] per prompt.
- [tg] python-telegram-bot Update handler — text, photo, document, video, sticker. File API download to tmp. Sticker webp materialize. Quote: native reply_to_message → [quoting: "..."]. Voice: a forwarded copy of one of the bot's own TTS sends is buffered with its text, recognised via `voice_ledger.py`'s sent-voice ledger (`<data_dir>/sent_voices.jsonl`, keyed by file_unique_id / send date). Any other voice (hers included) goes to `stt.py` when `[stt]` is enabled (download to `media/Voices`, configured command → transcript, audio path kept in the line); otherwise it is silently dropped.
- [wx] ILink.poll_messages (1s, retry-wrapped). Cursor atomic tmp+rename. Media: AES-128-ECB decrypt (3 key-shape fallbacks). PDF >20p: pdftotext → markitdown. Sticker caption routing: 0=suppress, 1=sticker-save, 1+text=ingest. Quote: iLink reference → [quoting: "..."].

## 4. Outbound

- [tg] split_for_tg — 4096-char, paragraph split. Streaming: edit_message_text ~1s/200ch throttle → final gfm_to_tg_html. Thinking: full text. Media: bot.send_photo/document/animation/video (TG CDN, no AES). Sticker: bot.send_sticker (webp).
- [wx] split_for_wechat — 200-char paragraph/sentence split. Media upload two-step CDN (getuploadurl → AES-128-ECB POST). CDN quirks: MicroMessenger UA required, ~1/3 flaky → 3 retries. Image downscale ≤250KB via sips. 550KB ceiling (chunked = FUTURE). Thinking: one bubble, full text.
- Lost-reply guard: synapse_core/hooks/visible_reply_guard.py (Stop hook, env-gated by the provider). Blocks once when the turn has an API message with ≥2 thinking blocks, no text, a tool_use, and nothing visible survives comment stripping; group prompts exempt.
- Ack strings: messages.py t(key, style) — cn/en pairs mandatory. Style persisted in BridgeState.voice_style.
- [tg] Shell receipts `shell.lie_down` 💤 / `shell.rotated*` 🌙 / `shell.transferred*` 🔄: rendered at tool_use (or rotate kick), queued on `_pending_notices`, shipped after the cycle's reply text; a textless cycle still ships them. `_notice_defer` marks a cycle in flight (check_flush / feed_turn / _drain_unsolicited); a rotate outside one sends at once.
- [tg] One action, one receipt: `transfer(rotate=True)` ships the combined `shell.transferred_rotated` and claims the rotation, so `shell_rotate` stays silent. Target shell = the other entry in marrow `[cortex].shells` (`TgConfig.shell_peer()`, fallback `[cortex].shell_peer_fallback`).

## 5. Resident listener (unsolicited turns)

- Turn classification: `_consume_non_turn_line` opens a turn on `system(task_notification)` (unsolicited — notification frame yields no text) OR `is_turn_event` (a main-thread `stream_event`/`assistant`/`user`/`result`, i.e. a CLI-initiated turn with no task_notification preamble); consecutive unsolicited turns possible (multiple background agents). Everything else (init/status/background_tasks_changed/task_*, rate_limit_event, any event with `parent_tool_use_id` set) is consumed, never drained. Subagent events (`parent_tool_use_id` set) are excluded from `is_turn_event` and, inside a collected turn, never contribute text.
- Provider (`synapse_core/providers/cc.py`): `poll_line(timeout)` — no liveness clock, `POLL_EOF` sentinel + `alive=False` on reader EOF; `recv(first_line=...)` processes a pre-read line before the queue.
- Shared `_deliver_reply` — turn-aware stream/drain delivers unsolicited turns inline; solicited turn returned to flush as normal.
- Resident idle listener: [tg] asyncio task under the flush `asyncio.Lock`, started post_init. [wx] daemon thread. Delivers background-task answers between turns; typing indicator runs during generation. Lazy respawn on EOF only — listener never respawns.
- Lock discipline: [tg] one asyncio.Lock serializes flush+listener. [wx] `_state_lock` is never held across recv; dedicated `_recv_lock` is the single-consumer guarantee on the provider stdout queue — flush holds it across send→drain→retry, listener across poll+drain. Strict ordering: `_recv_lock` outer, `_state_lock` inner. Any future stdout-queue consumer must take `_recv_lock`.
- Bridge-initiated delivery target (`_outbound_target`, used by shell `feed_turn` + idle listener) = live chat (`_pending_chat_id`), else config `[tg].chat_id`; bot seeded post_init via `attach_bot` so a restart delivers before any inbound message. Both None → WARNING + drain + drop.
- Storm alert `bridge_turn_storm` when >`unsolicited_storm_cap` (config, default 5) unsolicited turns land in one lock-hold.

## 6. Commands

- Dispatch: slash → picker digit → mm± bare → MODEL_ALIASES → forward.
- Key handlers: /clear (session close + sessionend fire), /resume (tri-mode: list/pick/direct + cross-project cwd resolve), /rewind + /regen (jsonl truncate + respawn), /cwd (preset switch, implicit /clear).
- [tg] unique: /tts off|on|auto (voice reply). Inline keyboard for /resume picker.
- [wx] unique: /switch (cross-channel session picker). /compact (cc protocol pipe).
- Full list → COMMANDS.md.

## 7. Session lifecycle

- SessionTracker (sessions.json, atomic write) — set on system{init}, forget on /clear.
- IdleFireLoop (30min scan) — cross-channel cleanup (claimed_away_hook + replay_bookmark); mid_scan three-way trigger (4h+10turns / 30turns+2h / 6h+4turns) via marrow.mid_scan subprocess.
- record_session → marrow.sessions upsert. Any bridge session visible to cli /switch.
- Boot resume: snapshot → state.session_id if jsonl exists.
- MARROW_BRIDGE=1 → marrow SessionEnd hook defers to bridge (bridge_owns marker, 12h TTL fallback).
- [wx] SleepWake: pyobjc will-sleep/did-wake → pause/reconnect/catchup.

## 8. TTS voice pipeline [tg]

- Pipeline: text → TTS provider → OGG Opus → bot.send_voice.
- Cascade: Qwen3 (free, best CN) → Volcengine (paid, ~300ms) → Edge-TTS (free, ~400ms).
- Toggle: /tts off (default) | on | auto (>N chars). Config-driven provider selection.

## 9. Safety nets

- AlertSink: file per alert + optional mw add-alert.
- HealthGate: dirty boot detection → alert.
- Provider death gate: session_id set = fake (swap killed), empty = real → critical.
- [tg] Shell note render: `note_render_alert_after` (3) consecutive failures → one `warn` / `shell_note_render_failed` alert; exit-0 resets the streak.
- [tg] Context broadcast: `ShellHost.after_turn` sends a plain `🗃️ Context <N>k` (N = occupancy rounded to k) via `_notify` when occupancy reaches a new tier — `[cortex].context_notify_start` (150k) then every `context_notify_step` (50k). Tier watermark `context_tier` lives in the shell ledger (one message per tier per window), zeroed by `fold_session` on rotate/respawn. `context_notify = false` disables. Independent of marrow's turn_inject nudge.
- [tg] Retry: python-telegram-bot built-in + custom backoff.
- [tg] Outbox (`synapse_tg/outbox.py`): the single delivery path. `_deliver_reply` durably enqueues every bubble of a reply in one batch (one persist, carrying `effect_id`/`seq`) to `<data_dir>/outbox.json` BEFORE any send is attempted — `on_durable` (`_flush_one` passes `_clear_inflight`) fires right after that persist, so a crash later (mid-send or after a restart) can never cause a transcript-recovered resend of something already sent or queued. It then drains immediately unless an older backlog is already stuck (a new thinking bubble is skipped rather than landing ahead of it). `TgLoop._send_lock` serializes every send (`_deliver_reply` + the `drain_outbox` job, every 5s) so order never inverts. A transient failure (NetworkError/TimedOut, or a RetryAfter the in-line retry gave up on; BadRequest and media/voice send failures stay permanent) stops the drain and schedules a retry; a permanent failure drops just that one item (text alerts `tg_send_rejected`, media/voice just logs) and the drain continues. Backoff (in-memory only) is `outbox_retry_base_sec * 2**(failures-1)` capped at `outbox_retry_cap_sec` (10/20/40/60/60s by default), extended to at least a RetryAfter hint; resets on a full drain. Caps `outbox_max_age_sec` / `outbox_max_items` and malformed items on load drop with a `tg_outbox_dropped` alert; a save failure alerts `tg_outbox_save_failed`. The next flushed private body for a chat with something stuck gets a one-line model note prepended only to what the provider receives (`_OUTBOX_MODEL_NOTE` — body/inflight preview/flush log stay clean), re-attached if the provider send itself fails. Voice bubbles probe `send_chat_action` before paying for TTS synthesis. Grep: `outbox: dropped`, `outbox: transient failure`, `outbox drained`, `reply queued`, `thinking skipped`.
- [wx] iLink retry: @with_retry exp backoff cap 5. SleepWakeObserver. cc stderr drain (deadlock prevention).
- Launchd KeepAlive + 30s throttle (both channels).

### 9.1 Circuit breaker (`synapse_core/breaker.py`) — the cortex main switch

- ONE persistent file stops the cortex shell's AUTONOMOUS activity (fed rounds / respawn-driven rounds) for the shells it covers. **The bridge itself keeps running and normal tg/wx chat is completely unaffected** — inbound messages flow, sessions spawn from user turns as usual. Survives every restart; only an explicit clear releases it.
- **State file** `<marrow config dir>/breaker.json` (= parent of `[marrow].db`, `TgConfig.marrow_config_dir()`):
  `{"scope": "all"|"cli"|"tg", "reason": "auto_fuse"|"manual", "ts": "<local iso>"}`.
  File ABSENT = clear. Corrupt / wrong-shape / empty scope = read as CLEAR + one warning (a broken breaker must never wedge the bridge). flock on a `.lock` sibling, tmp+`os.replace` write.
- **Fuse tally** `<marrow config dir>/fuse_events.json`: `{"events": [{"ts": "<iso>", "shell": "cli"|"tg"}, ...]}`. BOTH shells append here; entries older than `window_hours` are pruned on every write, so the post-write length IS the rolling cross-shell count.
- **The JSON file IS the cross-repo protocol** — cortex ships its own independent copy (`cortex/breaker.py`). Schema shared, code never imported (same rule as shell_state.py).
- **Duty hold union**: `breaker.covers(config_dir, shell)` (called by `_breaker_holds()`) ORs the breaker scope above with the sibling `<marrow config dir>/duty.json`'s `hold` (`duty_hold()`, read-only — this repo never writes duty.json, owned by cortex's `duty.py`, cortex/MAP.md §3.2). `hold` absent/corrupt → no duty hold (fail-open, same convention as the breaker itself).
- **Config: marrow only.** `[cortex.breaker]` in `~/.config/marrow/config.toml` (`enabled` / `fuse_threshold` / `window_hours` / `trip_message`), read directly by `breaker.settings()`. Deliberately NOT duplicated into the tg bridge config.
- **Choke point (tg)**: `ShellHost._fire` returns before feeding when `_breaker_holds()`. The ledger (`next_wake_at` / `pending_note` / `rotate_pending`) is left INTACT, so whatever was due delivers on the first round after a clear. It re-arms one idle window into the future so a past-due deadline cannot spin the scheduler.
- **Auto trip (tg)**: `ShellHost.after_turn`'s fuse branch calls `_record_fuse()` first → `breaker.record_fuse_and_maybe_trip(dir, "tg")`. Count >= `fuse_threshold` and `enabled` → scope="all", reason="auto_fuse"; `enabled = false` still tallies, never trips. On trip: a `critical` / `cortex_breaker_tripped` row via the loop's AlertSink plus a direct `bot.send_message` notice. The wrap-up FUSE prompt is then skipped (it is an autonomous feed), but `shell_respawn()` still runs — it only drops the oversized session; a fresh one is created by the next inbound user message.
- **Announcing a trip written by the OTHER shell**: the cli watchdog only writes breaker.json + a marrow alert row — it has no channel — so the chat notice comes from here. `_announce_breaker_trip()` compares the standing auto trip's `ts` against `breaker_announced_ts` in this shell's ledger and, when they differ, stamps the marker then sends `breaker.trip_message()` via `_notify`. Called at TWO checkpoints: unconditionally at the top of `after_turn` (fires within a turn while she is chatting) and in `_fire` just before the `_breaker_holds()` gate (covers the silent path, <= one idle window). Both are needed — an active conversation re-arms the scheduled round on every inbound message, so `_fire` alone could be starved indefinitely.
  - Exactly once per trip: the marker is stamped BEFORE the send, so a dead bot costs that one notice instead of re-announcing forever; a clear stamps `""` and a re-trip announces again. `_record_fuse` stamps the same marker for tg's OWN trips, which is what stops the checkpoint right after it from double-announcing. A manual pause is never announced (reason != `auto_fuse`) — trip_message describes a fuse breach.
  - Marker init (`_init_breaker_marker`, in `__init__`): a trip already standing at the FIRST ever boot is adopted silently, so the bridge never announces one that predates the marker. Once the key exists it is never re-adopted — that is what lets a trip written while the bridge was down still reach her on the first pass. `{count}` comes from `breaker.fuse_count()` (read-only tally, no event recorded).
- Clearing is cortex-side only (`/ct-duty` / `cortex.ctl duty|resume`) — the bridge never clears the breaker or duty.json. `ctl duty tg`/`ctl wake --shell tg` also books a due-now `next_wake_at` in `<state_dir>/tg.json` and kicks this host's scheduler socket, so the released shell fires at once instead of waiting out its idle window. No clear/resume message is sent: only the auto trip announces itself.
- Layering: the breaker is the OPERATIONAL switch. `[cortex].shells` in marrow config (single source, T7: `TgConfig.shell_active()` reads it directly, no local enable flag) is DEVELOPER-LAYER wiring ("is this shell installed at all") — not the way to pause or disable cortex.

### 9.2 tg + wx singleton boot
- Both `__main__.py` entries take a held, non-blocking `flock` on a boot lock (`_acquire_singleton_lock`; tg = `<data_dir>/synapse-tg.lock`, wx = `~/.config/synapse-wx/synapse-wx.lock`) instead of the old pidfile-kill dance. Second acquire on a live lock exits 1 immediately without touching the running instance. A stale lock from a dead pid is reclaimed for free — the kernel drops the flock the instant its holder's fd closes, so there is no pid probing.

## 10. Config and paths

- Data dir: ~/.config/synapse-{tg,wx}/ (alerts, health, sessions.json, bridge_state.json). [tg] also sent_voices.jsonl (sent-voice ledger, §3).
- Logs: ~/Library/Logs/synapse-{tg,wx}.{out,err}.log.
- Config: config.toml per channel (defaults in config.py). Template → config.toml.example.
- Auth: [tg] bot token in config. [wx] iLink QR → token.json.
- Plist: com.synapse-{tg,wx}.bridge. Template in deploy/.

## 11. Known gaps

- [wx] CDN media send failures are log-only, no AlertSink.
- [wx] 550KB upload ceiling; chunked upload = FUTURE.
- [tg] /compact not wired (cc protocol pipe pending).
- [tg] Quote outbound (reply_to_message_id) not tracked.
- [both] record_effort callable not wired for /effort → marrow sessions.
