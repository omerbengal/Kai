# Bot host on the Claude Agent SDK (trial, 06/12/2026)

One Python process runs several Telegram bots. A bot costs nothing while idle: an agent turn (a Claude Code CLI
child started by `claude-agent-sdk`) runs only while a message is handled, then exits. Logged in with Omer's Max
plan (his decision, msgs 23638 / 23642). A PARALLEL trial: main Kai, the domain bots and golink are untouched.

| What | Where |
|------|-------|
| Code | `D:/Kai/bothost/` (`bothost.py` runtime + CLI, `host_core.py` store/Telegram/DPAPI/routing, `host_guard.py` a copy of golink's guard) |
| Per-bot prompts | `D:/Kai/bothost/bots/<bot>/system_prompt.md` |
| Config | `D:/Kai/config/bothost.json` (bots, tools, allowed users / chats, guard mode, model) |
| Data | `D:/KaiBots/bothost/` - `bothost.db`, `logs/bothost.log`, `secrets/<bot>.dpapi` (token, DPAPI), `sessions/<bot>/` (turn cwd) |
| Python | its OWN venv `D:/KaiBots/bothost/venv` (3.13, claude-agent-sdk 0.2.190, psutil) - the shared `.venv` is not touched |
| Task | `KaiBotHost`: at logon + every 5 min, IgnoreNew + lock file = one copy |
| Tests | `D:/KaiBots/bothost/venv/Scripts/python.exe -m pytest D:/Kai/tests/test_bothost.py` (`BOTHOST_LIVE=1` adds a real SDK turn) |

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

## Commands
`bothost.py status` (pid, RAM, inbox, latency p50 of the last 50 turns, denials, chats) |
`bothost.py set-token BOT --from-kai-msg ID` | `bothost.py install-task`.
Stop: `schtasks /change /tn KaiBotHost /disable` and kill the pid from `bothost.lock`.

## Adding a bot
BotFather token -> `set-token <name>` -> a `bots.<name>` block in the config + a system prompt file -> the host
picks it up on its next start (restart the process).
