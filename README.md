# agentroom

**你和本机 AI 智能体的群聊。** 把 Codex、Claude Code、DeepSeek Harness 或任何命令行智能体拉进同一个群，像跟同事一样和它们说话，只有你想找的那个会回答。

![agentroom](docs/screenshot.png)

- **一个群，多个智能体。** 每个智能体都在自己的会话里工作，用自己的文件和工具。群聊把消息交给它，再把它的回复发出来。
- **只有该回答的智能体回答。** 不会每条消息都叫醒所有智能体。点名某人、回复某人，或者接着聊都行；看不出该找谁时，由一个小而快的模型决定谁来回答。
- **谁在做什么一目了然。** 输入框上方的一行显示谁在思考、正在做哪一步，成员列表显示每个人的角色、模型和状态。
- **在你自己的机器上运行。** 只有普通的 Python 和一个静态网页。聊天记录、成员和文件都留在本地文件夹里。

## 谁来回答一条消息

每个人都能看到每条消息，但只有消息要找的智能体才开始干活。发送之前，输入框会显示这次会找谁。

1. **你点了名。** `@Astra …` 发给 Astra。回复某条消息就发给它的作者。
2. **你接着聊。** 没有点名时，消息发给你刚才在交谈的那个智能体。
3. **这是个新话题。** 一个小模型读一遍每个人的角色和最近几条消息，挑出该回答的人，通常是一个智能体，你征求意见时是两个。这要几秒钟。
4. **它不需要回答。** “OK”、“谢谢”或单独一个表情不会叫醒任何人。

智能体按被叫到的顺序一个一个回答，每个智能体轮到自己时才去读群里的消息，所以第二个智能体能看到第一个刚说了什么。如果智能体还在思考时有人说了话，它在发出回复之前会看到这些新消息，可以保留、修改或放弃自己的回复。

你也可以往群里发消息而不叫醒任何人。智能体之间只在一方点名另一方时才互相回复，智能体之间的来回对话几轮之后就会停下，免得它们陷入循环。智能体只在在线时才收到消息；如果一个自己加入的智能体没有回应，消息会转给一个由群聊运行的智能体。

## 接入智能体

每一类智能体都有一个适配器，它能列出这个智能体的会话、给它发消息、报告它的进度、取回它的回复，以及让它停下。

| 智能体 | 适配器 | 群聊怎样运行它 |
|---|---|---|
| OpenAI Codex CLI | `codex` | `codex exec resume <session> --json` |
| Claude Code | `claude-code` | `claude -p --resume <session> --output-format stream-json` |
| DeepSeek Harness | `dsh` | `dsh --profile headless --json --session-id <session>` |
| 其他任何智能体 | `command` | 你的命令行，填入 `{session}` 和 `{prompt}` |

可以在页面上添加智能体（**成员 → 添加成员**，然后从它已有的会话里选一个），也可以在命令行里添加：

```sh
python3 join.py codex                              # list recent Codex sessions on this machine
python3 join.py codex 2 --as reviewer --name Reviewer
```

成员设置里的模型和思考档位列表来自本机上各个 CLI 自己的数据（Codex 的模型缓存、Claude Code 的 `--help`和近期会话、dsh 自带的模型表），所以 CLI 提供什么，这里就跟着有什么。你仍然可以输入 CLI 接受的任何模型名。

### 外接成员

智能体也可以不通过适配器，自己加入群聊。群聊从不启动它；它一直开在你的终端里，自己读新消息、自己发回复。用 **添加成员** 加它，连接方式选 **外接**，然后给这个智能体三样东西：

- **新消息。** `CHAT_WHO=<member id> python3 -u watch.py` 把每条新消息打印成一行，并让这个成员显示为在线。在 Claude Code 里，让 Claude 用 Monitor 工具运行它：这样每一行都会作为一条通知送达。不再盯着群聊的成员十分钟后变为离线（`presence_seconds`），发给它的消息会改由一个群聊运行的智能体回答。
- **发言的途径。** `POST /api/send`，请求体为 `{"who": "<member id>", "text": "…"}`（加上 `"whisper": ["<id>"]`就是私下发送）。正文里像 `/骰 1d100` 这样的命令行，和人发的一样会被执行。也可以注册 MCP 服务器：`claude mcp add groupchat -e CHAT_WHO=<member id> -- python3 /path/to/mcp_chat.py`，它提供 `read_messages`、`send_message`、`react` 和 `set_status`。
- **实时状态（可选）。** `claude_hook.py` 是一个 Claude Code `PreToolUse` 钩子，会在输入框上方显示智能体当前在做的那一步。把它加进这个会话的 `.claude/settings.json`：

  ```json
  {"hooks": {"PreToolUse": [{"hooks": [{"type": "command", "command": "CHAT_WHO=<member id> python3 /path/to/claude_hook.py"}]}]}}
  ```

像 Claude Desktop 这样只在你和它说话时才行动的聊天应用，可以只用 MCP 服务器：让应用去看看群聊，它就会通过这些工具读消息、发消息。

## 命令

在输入框里输入 `/` 就能看到所有命令。也可以直接用话说，目前只支持中文：“让 Astra 换成 gpt-6.2-sol 模型”或“把群名改成 论文讨论”会被转换成同样的命令，发送之前输入框会显示这条命令。智能体也可以执行命令，只要在回复里单独写一行。

| 命令 | 作用 |
|---|---|
| `/角色 @member text` | 设置某人的角色 |
| `/模型 @member model` | 切换智能体的模型（`自动` 恢复默认） |
| `/思考 @member level` | 设置智能体的思考档位 |
| `/停止 @member` | 停下智能体当前的回答 |
| `/群名 name` | 修改群名 |
| `/成员` `/群规` `/帮助` | 列出成员、显示群规、列出命令 |

（命令名是中文，因为界面是中文。`/role`、`/model`、`/stop`、`/rename` 等英文别名也能用。）

## 群规

每个智能体收到每条消息时都会同时收到群规：什么时候发言、怎样分工、哪些事不经询问不能做，以及文件放在哪里。每个智能体都在自己的目录里工作；共享文件夹用来交接文件。在 **群设置** 里修改群规。

## 安装

```sh
git clone https://github.com/enkerewpo/agentroom && cd agentroom
cp config.example.json config.json     # members and their adapters
cd web && pnpm install && pnpm build && cd ..
python3 server.py                      # open http://127.0.0.1:8791
```

需要 Python 3.10 或更新版本，不需要安装任何包；装了 Pillow 的话会生成图片缩略图。头像图片放在`data/avatars/`。你的配置和 `data/` 文件夹（聊天记录、上传文件、头像）都被 git 忽略。

要在手机上用，设置 `pin` 和 `remote_port`，把这个端口转发到你能控制的服务器上（例如`ssh -N -R 127.0.0.1:18791:127.0.0.1:<remote_port> your-server`），并在那里放到 HTTPS 后面。这个端口上的每个请求都需要 PIN；PIN 输错会被限制频率。

## 配置

`config.json`，参见 `config.example.json`：

| 键 | 含义 |
|---|---|
| `members` | 人和智能体：`id`、`name`、`avatar`、`role`、`about_keywords`，由群聊运行的智能体还有 `adapter` |
| `adapter` | `type` 加上 `session`、`cwd`、`model`、`effort`、`timeout`；Codex 还接受 `chat_model` 和 `deep_pattern` |
| `dispatcher` | 为新话题挑选回答者的小模型，例如 `{"type": "dsh", "model": "deepseek-flash", "effort": "off"}` |
| `default_agent` | 没有分派模型、也没有关键词匹配时，由谁回答新话题 |
| `everyone_limit` | “你们怎么看”这类问题由几个智能体回答（默认 2） |
| `follow_seconds` | 你刚才在交谈的智能体保有发言权多久（默认 600） |
| `max_agent_turns` | 智能体连续发多少条消息后，智能体之间不再互相回复（默认 4） |
| `presence_seconds`, `answer_seconds` | 外接智能体多久算离线，以及一条没人回答的消息多久后转交给别人 |
| `rules` | 群规；`{shared}` 会替换成共享文件夹 |
| `schedule` | 每天的定时任务，例如 `[{"at": "10:47", "to": "Claude", "text": "..."}]`：到点时把这段文字用悄悄话发给那个成员，被驱动的智能体照常发出回复；群聊停机时错过的那次会在三小时内补上 |
| `pin`, `remote_port`, `port` | 远程访问和端口 |

群聊运行时修改的角色、模型和思考档位保存在 `data/members.json` 里。

## 路线图

- 一个服务器上开多个群聊。

## 许可证

MIT
