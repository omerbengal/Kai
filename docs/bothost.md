# Bot host on the Claude Agent SDK (06/12/2026)

One Python process runs several Telegram bots. A bot costs nothing while idle: an agent turn (a Claude Code CLI
child started by `claude-agent-sdk`) runs only while a message is handled. Logged in with Omer's Max plan (his
decision, msgs 23638 / 23642). Bots on it: `kai_check` (test bot) and, since 06/12 08:06 (migration phase 1, msg
23670), **golink** - the link shortener. Main Kai and the other domain bots are untouched; they move one at a time,
each on Omer's go.

| What | Where |
|------|-------|
| Code | `D:/Kai/bothost/` (`bothost.py` runtime + CLI, `host_core.py` store/Telegram/DPAPI/routing, `host_guard.py` a copy of golink's guard) |
| Per-bot prompts | `D:/Kai/bothost/bots/<bot>/system_prompt.md` |
| Config | `D:/Kai/config/bothost.json` (bots, tools, allowed users / chats, guard mode, model) |
| Data | `D:/KaiBots/bothost/` - `bothost.db`, `logs/bothost.log`, `secrets/<bot>.dpapi` (token, DPAPI), `sessions/<bot>/` (turn cwd) |
| Python | its OWN venv `D:/KaiBots/bothost/venv` (3.13, claude-agent-sdk 0.2.190, psutil) - the shared `.venv` is not touched |
| Task | `KaiBotHost`: at logon + every 5 min, IgnoreNew + lock file = one copy |
| Tests | `D:/KaiBots/bothost/venv/Scripts/python.exe -m pytest D:/Kai/tests/test_bothost.py D:/Kai/tests/test_bothost_phase1.py` (`BOTHOST_LIVE=1` adds a real SDK turn) |

## Flow
getUpdates (per bot, long poll) -> the update is stored in `inbox` BEFORE the offset moves (a crash never loses a
message; on start, pending / interrupted items rerun unless a reply to them was already sent) -> routing in code:
- private chat: owner or `allowed_users` only; group: an approved chat (config `allowed_chats`, or the owner
  added the bot - auto-approved; added by anyone else = the bot leaves) AND an allowed sender. Others: ignored, logged in `denials`.
- owner commands in code: `/guard on|off|guests|all`.
- owner reply to a bot question -> `[MANAGER ANSWER]` turn in the question's chat.
- guard (per bot `off|guests|all`) -> otherwise one agent turn. One turn at a time per chat, `max_parallel_turns` overall.

## Restrictions of every turn (same as golink)
`tools=[]` (no built-ins), `setting_sources=[]` (no plugins / hooks / CLAUDE.md), `strict_mcp_config` with only the
bot's in-process tools (`reply`, `ask_omer`, `history_lookup`), `permission_mode=dontAsk`, a PreToolUse hook that
denies and logs any other tool name, env stripped of TELEGRAM_* / ANTHROPIC_API_KEY. `reply` output check (token,
local paths, buttons), max 2 replies + 1 question per message, `history_lookup` reads only the current chat.
Guest text is wrapped in a `<<<GUEST_DATA nonce>>>` block.

## Numbers (06/12/2026)
- Idle: 36 MB RSS (21 MB private) + the venv launcher 5 MB; no child process.
- During a turn: the CLI child peaks at ~234 MB, gone when the turn ends.
- Turn latency (Sonnet, message in to first reply sent): 2.8-4.0 s for a simple answer, 6.8 s when it first tried
  to reply with a path and the output check made it rewrite. Process start to SDK init: ~2.2 s.

## Extra tools (per bot, 06/12/2026, Omer msg 23650) - only `kai_check` has them
A bot gets these only if its config block names them; a bot without the keys gets none.
- `media.voice`: voice / audio is downloaded and transcribed by calling `scripts/transcribe.py --no_ack_lookup`
  as a subprocess (local Hebrew ASR, then Groq; the script is not modified). The transcript goes into the prompt
  and through the guard like the user's own text.
- `media.files`: photos and documents are saved to `D:/KaiBots/bothost/sandbox/<bot>/<chat_id>/`. Tools
  `list_files` and `read_file(name, page)` (`host_media.py`): text / PDF (pypdf) / DOCX as text inside a
  `<<<FILE nonce>>>` data block, images as an image block. `safe_path()` refuses absolute and drive paths, UNC,
  `~`, `..`, NUL, and anything whose real path (junctions resolved) is outside THAT chat's folder; each refusal is
  logged in `denials` (`sandbox_escape`). Guest documents are also scanned by the guard before the turn.
- `builtin_tools`: only `WebSearch` / `WebFetch` can be switched on (`BUILTIN_OK`); anything else in the list is
  dropped and stays disallowed. The PreToolUse hook runs `check_output` on every web call's input, so a URL or
  query carrying the token or a local path is denied (`web_input_blocked`).
- Measured: voice = 2.4 s transcription, 9.7 s to the first reply (a long note); web search + fetch = 18.6 s to
  the first reply; PDF 3.4 s; image 2.9 s. Live chat with Omer (20 turns): first reply p50 4.2 s (2.6-13.2).

## Commands
`bothost.py status` (pid, RAM, inbox, latency p50 of the last 50 turns, denials, chats) |
`bothost.py set-token BOT --from-kai-msg ID` | `bothost.py install-task`.
Stop: `schtasks /change /tn KaiBotHost /disable` and kill the pid from `bothost.lock`.

## Adding / removing a bot (hot, since 06/12)
The host re-reads `config/bothost.json` every 15 s (`Host.reconcile`): a bot that appears / is enabled starts, one
that is removed / disabled stops, one whose block changed restarts - the other bots keep running. A bot that fails
to start (for example golink while the old runner still holds its lock) is logged in `status.failed` and retried
after 60 s; the others are not affected. `bothost.py enable|disable BOT` flips the flag.
New simple bot: BotFather token -> `set-token <name>` -> a `bots.<name>` block + a system prompt file.
Only a CODE change of the host needs a process restart (kill the pid in `bothost.lock`, `schtasks /run /tn KaiBotHost`).

## Persistent session per bot (`host_session.PersistentSession`, 06/12)
One Claude CLI child per bot, opened on the first message (resuming the bot's stored session id, so the
conversation is the same across idle closes and host restarts; fresh after `rotate_turns`), kept open while a turn
runs, closed by the host's reaper after `idle_close_s` (default 600 = 10 min) with no turn. Measured on golink:
first message after idle 4.3 s to the reply (CLI start + resume), the next one 1.5 s. Used by golink now; the
`simple` kind (kai_check) still runs one `query()` per turn with a session per chat.

## Night mode and watchdog: one task
`KaiBotHost` (logon + every 5 min, IgnoreNew + `bothost.lock`) restarts a dead host within 5 min, for all bots.
A bot with `"night_mode": true` is stopped by the host in Kai's night window (`scripts/night_mode.py`: on only while
`tmp/night_mode_enabled` exists, 02:00-05:00 local) and started after it. golink: `false` (guests use it at any
hour, as before).

## golink on the host (kind `golink`, `bothost/host_golink.py`)
golink's own code in `bots/golink/` is NOT changed and stays the source of its behaviour: routing (golink_core:
roles, `allowed_users` by id incl. OmerEU, Omer-only answers, MFA codes, stranger reports), the guard, the
platform (Playwright + DPAPI login, the same `browser_profile`, the same chromium-1117), the system prompt,
`config/golink.json`, `D:/KaiBots/golink/golink.db` (history, questions, offset, session id) and `golink.log`.
Swapped: (1) polling - the host polls the token, stores each update in its inbox first, then calls golink's
`Bot.handle()`; (2) the brain - instead of `claude -p --resume` per message (+ golink_mcp.py + a local HTTP tool
server) one persistent SDK session with the same four tools as in-process tools named `mcp__golink__*` that call
`Bot.tool()` directly, the same isolation (no built-ins, no settings / plugins / hooks / CLAUDE.md, strict MCP,
dontAsk, PreToolUse deny hook) and the same cwd `D:/KaiBots/golink/session`, so the old session id resumed as is.
The host venv got playwright 1.44.0 (`--no-deps`, greenlet 3.5 - 3.0.3 has no 3.13 wheel), pyee 11.1.0, pywin32,
pymupdf. The runtime holds `D:/KaiBots/golink/golink.lock` with the host's pid, so the old `golink_bot.py run`
exits "already running" - the two can never poll the token at once.
- Telegram: nothing changed - same token, group (Kai GoIDF), admin rights, no webhook (getUpdates both before and
  after), privacy mode on but the bot is an admin so it sees every message.
- Cutover 06/12 08:06: old task `KaiGolinkBot` disabled + its process killed, `bothost.py enable golink` -
  ~13 s without a poller (Telegram held the updates; pending 0 after).
- **Rollback (one line):** `D:/KaiBots/bothost/venv/Scripts/python.exe D:/Kai/bothost/bothost.py rollback golink`
  = disable in the host, wait until the host let go of the lock (a running turn finishes first), then
  `schtasks /change /tn KaiGolinkBot /enable` + `/run`. The old runner is intact and resumes from the same offset,
  history and session. Tested 06/12 08:09: rollback 11 s, and back with `bothost.py cutover golink` in 5 s.
- Idle RAM: before = host 32.6 + launcher 5.4 + old golink 30.0 = 68 MB RSS (40 MB private); after = host 39.8 +
  launcher 5.3 = 45 MB RSS (23 MB private). While golink's session is open: + ~190 MB CLI child, gone 10 min
  after the last message.

## Next bots (phase 2+): the Claude Code domain bots - designed, NOT built yet
Plan (msg 23666): run each with `cwd=D:/KaiBots/<bot>` + `setting_sources=["project"]` so its own CLAUDE.md,
`.claude/settings.json` hooks and permissions load unchanged, plus a "plugin-compatible" in-process MCP server
named `plugin_telegram_telegram` (reply / react / edit_message / download_attachment with the plugin's argument
names) and the plugin's `<channel source="telegram" chat_id message_id user ts ...>` inbound text, so
bot_tg / bot_typing / guard / ack_live hooks work as they do today. A new runtime kind (`claude_code`) plugs into
`Host.make_runtime` and uses `PersistentSession` (busy also = background agents still running). Order: jobs first, then the other domain bots one by one. Main Kai and one domain bot stay as they are.
