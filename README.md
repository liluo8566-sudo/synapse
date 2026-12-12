# Synapse

Channel-agnostic LLM bridge for Claude Code — Telegram + WeChat, with optional marrow memory.

## Quick start — Telegram

1. Fork + clone
2. `pip install -e ".[tg]"` (or `uv sync --extra tg`)
3. `cp config.toml.example ~/.config/synapse-tg/config.toml`
4. Fill in `[bot] token` (from @BotFather)
5. `python -m synapse_tg`

## Quick start — WeChat

1. Fork + clone
2. `pip install -e ".[wx]"`
3. `python -c "from synapse_wx.ilink import ILinkClient; ILinkClient().login()"` — scan QR, note your wxid
4. `cp config.toml.example ~/.config/synapse-wx/config.toml`
5. Fill in `[user] target_wxid`
6. `python -m synapse_wx`

## Marrow integration (optional)

Set `marrow_bridge = true` in `[provider]` and fill in `[marrow]` section.
Requires [marrow](https://github.com/Jaynechu/marrow) installed separately.

## Configuration

`config.toml.example` — all sections annotated. Key sections:

- `[provider]` — cc path, cwd, marrow toggle, `system_prompt_files` (replace default system prompt)
- `[persona]` — user/assistant display names
- `[cwd_presets]` — named shortcuts for `/cwd N` (key = menu label, order = digit)
- `[marrow]` — db path + sessionend command template
- `[qidu] notebook_dir` — optional: syncs a qidu book-server's markdown
  export (highlights/annotations) into a local vault directory, one file
  per book. Empty = disabled.
- `[bark] push_url` — optional: Bark device URL (https://github.com/Finb/Bark).
  When set, each assistant reply fires a push notification to the device.
  `icon` (image URL) and `max_chars` (body truncation, default 150) are optional.
- `[stt]` — optional: speech-to-text for inbound Telegram voice messages (Telegram only).
  Set `enabled = true` and `command`, an argv list where `{input}` is the downloaded
  .ogg and `{output_dir}` a fresh temp dir; the transcript is the first `*.txt` the
  command writes there, else its stdout. The transcript is buffered next to the audio
  path. `timeout` (seconds, default 30) kills a slow run. Off by default; example in
  `config.toml.example`.
- `[tg] reaction_events` — inbound Telegram emoji reactions, private chat only
  (default true). When the user reacts to a message, the model gets a
  `[reaction +X -Y] on ...` line and may reply, react back, or stay silent.
  To react, the model puts `<react>EMOJI</react>` in its reply (reacts to the
  last message of the batch) or `<react to="FRAGMENT">EMOJI</react>` (reacts
  to the newest message containing FRAGMENT; in groups FRAGMENT may be a
  sender's name); the tag is stripped before sending. Outbound `<react>`
  works in the private chat and in groups, and is unaffected by
  `reaction_events = false`.
- `[tg] group_open_ids` — group chat ids (also listed in `group_ids`) where the mention gate is skipped, so every human member's message reaches the LLM. No auto-merge with `group_ids`.
- `[tg] group_rider_bot_ids` — bot user ids whose group text is buffered as context only: it rides along with the next flush and never starts a reply; all other bots are dropped.
- `[tg] group_rider_skip_prefixes` — non-empty strings; a rider message whose text starts with one of them is dropped entirely (never buffered, never reaches the LLM). Default empty.
- `[tg] group_rider_wake_prefixes` — non-empty strings; a rider bot message in a `group_ids` chat whose text starts with one of them wakes the bot like an admitted group message (the reply goes to that group). Shares the `group_bot_wake_cap` streak: once the cap is hit it rides as a normal rider. Skip prefixes win if both match. Default empty.
- `[tg] group_bot_wake_ids` — group chat ids (also listed in `group_ids`, or the Telegram filter drops them) where a non-rider bot's message starts a reply (other bots stay dropped). A human message in the chat resets the bot-only streak. Default empty.
- `[tg] group_bot_wake_cap` — max consecutive bot messages admitted per `group_bot_wake_ids` chat with no human message in between; later bot messages are buffered as riders and never wake. Default 10.
- `[tg] group_skip_texts` — non-empty strings; a group message whose whole stripped text equals one of them is dropped for any sender (owner, members, bots) before any other handling. Exact match, not prefix (e.g. another bot's button press `📊 status`). Default empty.
- `[tg] thinking_skip_chat_ids` — chat ids where the 💭 thinking bubble is never sent; the reply still goes out. Default empty.
- `[provider] reply_guard_nudge` — lost-reply guard (default on; empty string = off).
  When a turn ends with nothing visible after a reply was written into thinking
  right before a tool call, a Stop hook makes the model write it out once. If the turn
  has visible text but that thinking is mostly non-ASCII (a draft, usually in the user's
  language), the hook asks once for whatever the final message left out (fixed text, not
  this key). Register
  `<venv>/bin/python -m synapse_core.hooks.visible_reply_guard` as a `Stop` hook in
  `~/.claude/settings.json`; it is a no-op outside bridge sessions.
- Message effects and spoilers (private chat only, no config key): the model
  puts `<effect>EMOJI</effect>` anywhere in a reply to add a full-screen
  effect to the reply's first bubble (one per reply; available: 🔥 👍 👎 ❤️
  🎉 💩). A `spoiler` attribute on an `<image>`/`<gif>`/`<video>` tag
  (`<image path="..." spoiler/>`) blurs that media until tapped.

## Commands

See `COMMANDS.md` for the full list. Core commands: `/clear`, `/resume`, `/model`, `/info`,
`/thinking`, `/effort`, `/cwd`, `/rewind`, `/regen`, `/help`.

## Channels

- `synapse_core/` — shared library: command registry, providers, session lifecycle
- `synapse_tg/` — Telegram bridge (python-telegram-bot)
- `synapse_wx/` — WeChat bridge (iLink HTTP)

## Running as a service (macOS)

Templates in `deploy/`. Copy, fill in your paths, then:

```sh
cp deploy/com.synapse-wx.bridge.plist.template ~/Library/LaunchAgents/com.synapse-wx.bridge.plist
# edit WorkingDirectory + ProgramArguments
launchctl load ~/Library/LaunchAgents/com.synapse-wx.bridge.plist
```

Telegram equivalent: create a plist following the same pattern with `python -m synapse_tg`.

## Requirements

- macOS
- Python 3.12+
- Claude Code CLI (`claude` on PATH, authenticated)
- Channel token: Telegram bot token **or** WeChat iLink QR login

## License

MIT
