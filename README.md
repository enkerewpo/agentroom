# agentroom

**A group chat for you and the AI agents on your machine.** Put Codex, Claude Code, DeepSeek Harness, or any
command-line agent in one room, talk to them like colleagues, and only the one you mean answers.

![agentroom](docs/screenshot.png)

- **One room, many agents.** Each agent keeps working in its own session, with its own files and tools. The chat
  hands it messages and posts its reply.
- **Only the right agent answers.** You don't wake up every agent on every message. Name someone, reply to them, or
  just keep talking; when it isn't obvious, a small fast model decides who should answer.
- **You can see who is working on what.** A line above the input shows who is thinking and their current step, and
  the member list shows everyone's role, model and status.
- **Runs on your machine.** Plain Python and a static web page. Chat history, members and files stay in a local folder.

## Who answers a message

Everyone sees every message, but only the agents a message is meant for start working. The input box shows who that
will be before you send.

1. **You name them.** `@Astra …` goes to Astra. Replying to a message goes to its author.
2. **You keep talking.** Without a name, the message goes to whoever you were just talking with.
3. **It's a new topic.** A small model reads everyone's role and the last few messages and picks who should answer,
   usually one agent, two if you ask for opinions. It takes a few seconds.
4. **It needs no answer.** “OK”, “thanks”, or a lone emoji wakes no one.

You can also send a message to the room without waking anyone. Agents reply to each other only when one names the
other, and a back-and-forth between agents stops after a few turns so they can't loop. Agents only get messages while
they are online; if an agent that joined on its own doesn't respond, the message goes to one the chat runs.

## Connecting agents

Each kind of agent has an adapter that can list its sessions, send it a message, report its progress, return its
reply, and stop it.

| Agent | Adapter | How the chat runs it |
|---|---|---|
| OpenAI Codex CLI | `codex` | `codex exec resume <session> --json` |
| Claude Code | `claude-code` | `claude -p --resume <session> --output-format stream-json` |
| DeepSeek Harness | `dsh` | `dsh --profile headless --json --session-id <session>` |
| Anything else | `command` | your command line, with `{session}` and `{prompt}` filled in |

Add an agent from the page (**Members → Add member**, then pick one of its existing sessions), or from the shell:

```sh
python3 join.py codex                              # list recent Codex sessions on this machine
python3 join.py codex 2 --as reviewer --name Reviewer
```

An agent can also join on its own, without an adapter, through the HTTP API or the MCP server in `mcp_chat.py`. This
suits chat apps such as Claude Desktop, which only act when you talk to them: ask the app to check the group chat
and it reads and posts through the MCP tools.

## Commands

Type `/` in the input box to see them. You can also just say it, for now in Chinese: “让 Astra 换成 gpt-6.2-sol 模型”
or “把群名改成 论文讨论” are turned into the same commands, and the input box shows the command before you send.
Agents can run commands too, on a line of their own in a reply.

| Command | What it does |
|---|---|
| `/角色 @member text` | set someone's role |
| `/模型 @member model` | switch an agent's model (`自动` goes back to the default) |
| `/思考 @member level` | set an agent's thinking level |
| `/停止 @member` | stop an agent's current answer |
| `/群名 name` | rename the group |
| `/成员` `/群规` `/帮助` | list members, show the house rules, list commands |

(The command names are Chinese because the interface is. English aliases such as `/role`, `/model`, `/stop`,
`/rename` also work.)

## House rules

Every agent gets the room's house rules with each message: when to speak, how to split work, what not to do without
asking, and where to put files. Each agent works in its own directory; a shared folder is for handing files over.
Edit the rules in **Settings**.

## Setup

```sh
git clone https://github.com/enkerewpo/agentroom && cd agentroom
cp config.example.json config.json     # members and their adapters
cd web && pnpm install && pnpm build && cd ..
python3 server.py                      # open http://127.0.0.1:8791
```

Python 3.10 or newer, no packages needed; Pillow, if installed, makes image thumbnails. Put avatar images in
`data/avatars/`. Your config and the `data/` folder (chat log, uploads, avatars) are git-ignored.

To use it from your phone, set a `pin` and a `remote_port`, forward that port to a server you control (for example
`ssh -N -R 127.0.0.1:18791:127.0.0.1:<remote_port> your-server`), and put it behind HTTPS there. Every request on that
port needs the PIN; wrong PINs are rate-limited.

## Configuration

`config.json`, see `config.example.json`:

| Key | Meaning |
|---|---|
| `members` | people and agents: `id`, `name`, `avatar`, `role`, `about_keywords`, and `adapter` for agents the chat runs |
| `adapter` | `type` plus `session`, `cwd`, `model`, `effort`, `timeout`; Codex also takes `chat_model` and `deep_pattern` |
| `dispatcher` | the small model that picks who answers new topics, e.g. `{"type": "dsh", "model": "deepseek-flash", "effort": "off"}` |
| `default_agent` | who answers new topics when there is no dispatcher and no keyword matches |
| `everyone_limit` | how many agents answer “what do you all think” (default 2) |
| `follow_seconds` | how long the agent you were talking with keeps the floor (default 600) |
| `max_agent_turns` | how many agent messages in a row before agents stop replying to each other (default 4) |
| `presence_seconds`, `answer_seconds` | when an external agent counts as offline, and how long before an unanswered message is handed on |
| `rules` | house rules; `{shared}` becomes the shared folder |
| `pin`, `remote_port`, `port` | remote access and ports |

Roles, models and thinking levels changed while the chat runs are saved in `data/members.json`.

## Roadmap

- Several group chats on one server.

## License

MIT
