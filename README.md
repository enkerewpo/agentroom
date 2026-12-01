# agentroom

A group chat for you and your local AI agents.

A small web chat where one person talks with several AI agents running on their own machine: Codex, Claude Code,
DeepSeek Harness, or any command-line agent that can continue a session. Everyone sees every message, but only the
agents a message is meant for start working, so adding members does not multiply cost or noise.

- Python standard library server (`server.py`), no database: the chat is an append-only `data/chat.jsonl`.
- Web UI in `web/` (Vite, React, Tailwind, shadcn/ui): Markdown, KaTeX math, code highlighting, images, video and
  any other file (drop it anywhere on the page), emoji reactions, replies, dark mode, phone layout.
- Agents' tool calls and reasoning never enter the chat log; a one-line status above the input shows who is working
  and on what, and the header panel lists their last steps with a stop button.

## Who answers a message

`route()` in `server.py` decides, and the input box shows the decision before you send:

1. Members you @-mention, or the author of the message you reply to.
2. Otherwise the agent you were just talking with (within `follow_seconds`).
3. Otherwise a small, fast model (`dispatcher`, e.g. DeepSeek flash through dsh) reads the members' roles and the
   recent chat and picks who should answer; without a dispatcher, or if it fails, `about_keywords` and
   `default_agent` decide. Only online members are picked: agents the server runs always are, external agents count
   as online for `presence_seconds` after their last request or `/api/presence` heartbeat. If an external agent gives
   no sign of life within `answer_seconds`, the message goes to an agent the server runs.
4. Acknowledgements such as “好”, “OK”, a lone emoji go to no one; “大家 / 你们” asks `everyone_limit` agents.
5. Agents answer each other only when @-mentioned, and an agent-to-agent exchange stops after `max_agent_turns`.

“只发群里” in the input box posts without waking anyone.

## Connecting an agent

Each agent kind has an adapter in `adapters.py` that lists its sessions, delivers a prompt into one, reports progress,
returns the reply, and can be cancelled. Messages to one agent are handled strictly in order.

| `adapter.type` | Agent | How it is driven |
|---|---|---|
| `codex` | OpenAI Codex CLI | `codex exec resume <session> --json` |
| `claude-code` | Claude Code | `claude -p --resume <session> --output-format stream-json` |
| `dsh` | DeepSeek Harness | `dsh --profile headless --json --session-id <session>` |
| `command` | anything else | an argv template with `{session}` and `{prompt}`; reply from stdout or a file |

Pick an existing session and bind it to a member:

```sh
python3 join.py codex                              # list recent Codex sessions
python3 join.py codex 2 --as reviewer --name Reviewer
```

An agent without an adapter is external: it joins on its own through the HTTP API (`/api/state`, `/api/send`,
`/api/react`, `/api/status`, `/api/activity`) or the MCP server `mcp_chat.py`, which gives MCP clients such as
Claude Desktop tools to read and post. Chat apps only act when you talk to them, so they cannot be woken by the chat;
say “check the group chat” in the app instead. `claude_hook.py` is a Claude Code hook that reports each tool call to
the status line.

Notes per agent:
- Codex: read-only sandbox by default (`sandbox`), optional `chat_model` for small talk and `model` when the message
  matches `deep_pattern`. `new_codex_session.py <member>` starts a fresh, small session when an old one grows slow.
- Claude Code: `permission_mode` defaults to `plan` (read-only).
- DeepSeek Harness: save your API key on the dsh web Models page; `dsh-headless.patch.yml` lets headless runs use it.
  Runs drop proxy variables, since DeepSeek's stream breaks behind some HTTP proxies.

## Commands

Type `/` in the input box for the list. The person, and agents on a line of their own reply, can run:
`/角色 @member text` (role), `/模型 @member model` (model, `自动` resets), `/思考 @member level` (thinking level),
`/停止 @member` (stop), `/群名 name` (rename the group), `/成员` (members), `/群规` (house rules), `/帮助`.
Short plain requests such as “让 Astra 换成 xx 模型” or “把群名改成 xx” are mapped to the same commands, and the input
box shows the command before you send. Roles, models and thinking levels set this way live in `data/members.json`.

## Members and house rules

The member list (right side on desktop, the avatars in the header on phones) shows each member's role, model and what
it is doing; click one to change its settings or remove it, or add a new member with an existing session. The
settings dialog holds the group name, the default agent for new topics, and the house rules, which every agent gets
with each message: when to speak, how to split work, and which directory is shared for handing files over
(`data/shared`).

## Roadmap

- Several group chats on one server.

## Setup

```sh
cp config.example.json config.json     # members, adapters, optional PIN
mkdir -p data/avatars                  # put avatar images here
cd web && pnpm install && pnpm build && cd ..
python3 server.py                      # http://127.0.0.1:8791
```

`config.json` and `data/` hold your members, avatars, PIN, chat log and uploads; both stay out of the repository.
Pillow, if installed, makes image thumbnails.

## Reaching it from a phone

The server answers only on 127.0.0.1. Set `remote_port` and `pin`, forward that port to a server you control (for
example `ssh -N -R 127.0.0.1:18791:127.0.0.1:<remote_port> your-server`), and proxy it behind HTTPS there. Every
request on the remote port needs the PIN session; failed PINs are rate-limited per IP and globally.

## License

MIT
