"""适配器：聊天服务器怎样把一条消息交给某一类本地智能体，再把它的回复取回来。

每个适配器都做同样的四件事，所以服务器和页面对所有智能体一视同仁：
  sessions()  列出本机上这个智能体已有的会话，供 join.py 挑选
  run()       把一条提示（外加图片路径）送进配置好的会话，阻塞到拿到回复
  on_phase / on_activity 回调在它工作时报告粗略状态（“思考中”）和一行动作（“执行 rg ...”）
  cancel()    停止正在进行的运行

智能体的工具调用和推理只会出现在实时状态行里，聊天记录只收最终回复。
没有适配器的智能体是“外接”的：它通过 HTTP API 或 mcp_chat.py 自己加入。
"""
import functools, json, os, re, shlex, shutil, signal, subprocess, tempfile, threading, time, uuid
from pathlib import Path


def _cached(seconds):
    """把方法的结果记住一段时间：模型目录来自很少变化的文件和 CLI 帮助。"""
    def wrap(f):
        memo = {}
        @functools.wraps(f)
        def inner(self):
            key = type(self)
            if key not in memo or time.time() - memo[key][0] > seconds: memo[key] = (time.time(), f(self))
            return memo[key][1]
        return inner
    return wrap


class AdapterError(Exception):
    pass


class Adapter:
    sees_images = False   # run() 是否把图片直接交给模型（否则把图片路径写进提示）
    PERMISSION = None   # 权限设置：(config 里的键, 默认值, [(值, 给人看的说明)])；None 表示这个 CLI 没有可选的权限

    def catalog(self):
        """这个 CLI 提供的模型，从 CLI 自己的数据读取：[{'id', 'name', 'efforts'}]。CLI 接受的其他名字照样可用；
        对不公布列表的 CLI，配置里可以加 `models` 和 `efforts`。"""
        return []

    def models_hint(self):
        return [m for m in dict.fromkeys([*self.conf.get('models', []), self.conf.get('model'), self.conf.get('chat_model'),
                                          *(m['id'] for m in self.catalog())]) if m]

    def efforts(self, model=None):
        """某个模型的思考档位；不知道是哪个模型时，返回任一模型接受的所有档位。"""
        cat = self.catalog()
        own = next((m['efforts'] for m in cat if m['id'] == model and m.get('efforts')), None)
        return own or list(dict.fromkeys(e for m in cat for e in m.get('efforts') or [])) or self.conf.get('efforts', [])

    def __init__(self, conf):
        self.conf, self.proc, self.cancelled = conf, None, False

    def sessions(self):
        return []

    def run(self, prompt, images, on_phase, on_activity):
        raise NotImplementedError

    def cancel(self):
        self.cancelled = True
        self._kill()

    def _kill(self):
        """杀掉 CLI 和它启动的所有进程：留下一个占着输出管道的子进程，run() 就会一直等下去。
        CLI 运行在自己的进程组里（start_new_session），所以这不会波及聊天服务器。"""
        if self.proc and self.proc.poll() is None:
            try: os.killpg(self.proc.pid, signal.SIGKILL)
            except ProcessLookupError: pass

    def _spawn(self, cmd, timeout, env=None):
        """启动智能体的 CLI；模型服务卡住时由看门狗杀掉它。"""
        self.cancelled = False
        self.proc = subprocess.Popen(cmd, cwd=os.path.expanduser(self.conf.get('cwd') or '') or None, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, text=True, start_new_session=True, env=env)
        watchdog = threading.Timer(timeout, self._kill); watchdog.start()
        return self.proc, watchdog

    def _finish(self, p, watchdog, timeout):
        p.wait(); watchdog.cancel()
        if self.cancelled: raise AdapterError('已取消')
        if p.returncode and p.returncode < 0: raise AdapterError(f'{timeout // 60} 分钟内没有回复，已停止')
        if p.returncode: raise AdapterError((p.stderr.read() or '').strip()[-300:] or f'退出码 {p.returncode}')


class Codex(Adapter):
    """OpenAI Codex CLI：`codex exec resume <session> --json`；最后一条智能体消息用 -o 写进文件。"""
    sees_images = True
    PERMISSION = ('sandbox', 'read-only', [('read-only', '只读'), ('workspace-write', '可以改工作目录'), ('danger-full-access', '不限制')])

    @_cached(600)
    def catalog(self):
        # CLI 在这里保存已登录账号能用的模型列表；隐藏的是内部模型。
        try: ms = json.loads(Path('~/.codex/models_cache.json').expanduser().read_text())['models']
        except (OSError, ValueError, KeyError): return []
        return [{'id': m['slug'], 'name': m.get('display_name') or m['slug'],
                 'efforts': [e['effort'] for e in m.get('supported_reasoning_levels') or []]} for m in ms if m.get('visibility') != 'hide']
    PHASES = {'reasoning': '思考中', 'command_execution': '查阅文件', 'file_change': '修改文件', 'mcp_tool_call': '调用工具',
              'web_search': '查阅资料', 'agent_message': '撰写回复'}

    def sessions(self):
        names = {}   # 用户起的（或 Codex 生成的）会话名，以最新的为准
        try:
            for line in Path('~/.codex/session_index.jsonl').expanduser().read_text().splitlines():
                try: e = json.loads(line); names[e['id']] = e.get('thread_name') or names.get(e['id'])
                except (ValueError, KeyError): pass
        except OSError: pass
        out = []
        for f in sorted(Path('~/.codex/sessions').expanduser().rglob('rollout-*.jsonl'), key=lambda f: f.stat().st_mtime, reverse=True)[:30]:
            sid = re.search(r'([0-9a-f]{8}-[0-9a-f-]{27})\.jsonl$', f.name)
            sid = sid.group(1) if sid else f.stem
            out.append({'id': sid, 'title': names.get(sid) or _first_user_text(f), 'path': str(f), 'updated': int(f.stat().st_mtime), 'project': _cwd(f)})
        return out

    def run(self, prompt, images, on_phase, on_activity):
        c, timeout = self.conf, self.conf.get('timeout', 180)
        with tempfile.TemporaryDirectory() as t:
            out = Path(t) / 'out.md'
            head = ['codex', 'exec', 'resume', c['session']] if c.get('session') else ['codex', 'exec']   # 没有会话时开一个新的
            cmd = [*head, '--json', *[x for p in images for x in ('-i', p)],
                   '-c', f'model_reasoning_effort="{c.get("effort", "low")}"', '-c', f'sandbox_mode="{c.get("sandbox") or "read-only"}"',
                   '--skip-git-repo-check', '-o', str(out), prompt]
            if c.get('model'): cmd[len(head):len(head)] = ['-m', c['model']]
            p, watchdog = self._spawn(cmd, timeout)
            for line in p.stdout:
                try: ev = json.loads(line)
                except ValueError: continue
                if ev.get('type') == 'thread.started' and not c.get('session'): c['session'] = ev.get('thread_id')
                item = ev.get('item') or {}
                if item.get('type') in self.PHASES: on_phase(self.PHASES[item['type']])
                if ev.get('type') != 'item.started': continue
                if item.get('type') == 'command_execution':
                    on_activity('执行 ' + re.sub(r"^/bin/zsh -lc '(.*)'$", r'\1', item.get('command', ''), flags=re.S))
                elif item.get('type') == 'mcp_tool_call':
                    on_activity('调用 %s/%s' % (item.get('server'), item.get('tool')))
                elif item.get('type') == 'web_search':
                    on_activity('搜索 ' + str(item.get('query') or ''))
            self._finish(p, watchdog, timeout)
            reply = out.read_text().strip() if out.exists() else ''
        return re.sub(r'\n*:codex-[\w-]+\{[^}]*\}', '', reply).strip()   # Codex 的界面指令不是聊天文字


class ClaudeCode(Adapter):
    """Anthropic Claude Code CLI：`claude -p --resume <session> --output-format stream-json`。
    它没有图片参数，所以图片路径写进提示，由 Claude 用 Read 工具打开。"""
    PERMISSION = ('permission_mode', 'plan', [('plan', '只读'), ('acceptEdits', '可以改文件'), ('auto', '自动判断'), ('bypassPermissions', '不限制')])

    @_cached(600)
    def catalog(self):
        # Claude Code 不公布模型列表：取它 --help 里列出的别名和思考档位，再加上本机近期会话
        # 实际用过的完整模型 id。
        try: help_text = subprocess.run(['claude', '--help'], capture_output=True, text=True, timeout=20).stdout
        except (OSError, subprocess.SubprocessError): help_text = ''
        flat = ' '.join(help_text.split())
        m = re.search(r'--effort <level>.*?\(([^)]*)\)', flat)
        efforts = [e.strip() for e in m.group(1).split(',')] if m else []
        m = re.search(r'--model <model>(.*?)--\w', flat)
        names = re.findall(r"'([a-z][\w.-]*)'", m.group(1)) if m else []
        logs = sorted(Path('~/.claude/projects').expanduser().glob('*/*.jsonl'), key=lambda f: f.stat().st_mtime, reverse=True)[:40]
        for f in logs:
            with open(f, 'rb') as fh:
                fh.seek(max(0, f.stat().st_size - 200_000))
                names += re.findall(r'"model":"(claude-[\w.-]+)"', fh.read().decode('utf-8', 'ignore'))
        return [{'id': n, 'name': n, 'efforts': efforts} for n in dict.fromkeys(names)]

    def sessions(self):
        out = []
        for f in sorted(Path('~/.claude/projects').expanduser().glob('*/*.jsonl'), key=lambda f: f.stat().st_mtime, reverse=True)[:30]:
            # Claude Code 记录了会话自己的标题（用户设的，否则是它生成的）和工作目录。
            with f.open('rb') as fh:
                fh.seek(max(0, f.stat().st_size - 400_000)); tail = fh.read().decode('utf-8', 'ignore')
            titles = re.findall(r'"customTitle":"([^"]*)"', tail) or re.findall(r'"aiTitle":"([^"]*)"', tail)
            out.append({'id': f.stem, 'title': titles[-1] if titles else _first_user_text(f), 'path': str(f), 'updated': int(f.stat().st_mtime),
                        'project': _cwd(f) or f.parent.name})
        return out

    def run(self, prompt, images, on_phase, on_activity):
        c, timeout = self.conf, self.conf.get('timeout', 300)
        new = not c.get('session')
        if new: c['session'] = str(uuid.uuid4())   # 没有会话时用一个新 id 开会话
        cmd = ['claude', '-p', '--session-id' if new else '--resume', c['session'], '--output-format', 'stream-json', '--verbose',
               '--permission-mode', c.get('permission_mode') or 'plan', *c.get('args', []), prompt]
        if c.get('model'): cmd[2:2] = ['--model', c['model']]
        if c.get('effort'): cmd[2:2] = ['--effort', c['effort']]
        p, watchdog = self._spawn(cmd, timeout)
        reply = ''
        for line in p.stdout:
            try: ev = json.loads(line)
            except ValueError: continue
            if ev.get('type') == 'assistant':
                for part in (ev.get('message') or {}).get('content') or []:
                    if part.get('type') == 'thinking': on_phase('思考中')
                    elif part.get('type') == 'text': on_phase('撰写回复')
                    elif part.get('type') == 'tool_use':
                        on_phase('查阅文件')
                        arg = part.get('input') or {}
                        on_activity('%s %s' % (part.get('name'), arg.get('file_path') or arg.get('command') or arg.get('pattern') or ''))
            elif ev.get('type') == 'result':
                if ev.get('is_error'): raise AdapterError(str(ev.get('result') or ev.get('subtype'))[:300])
                reply = ev.get('result') or ''
        self._finish(p, watchdog, timeout)
        return reply.strip()


class Dsh(Adapter):
    """DeepSeek Harness：`dsh --profile headless --json --session-id <id>`；final 事件带着回复文字。
    headless 配置自带的凭据插件是关着的，所以 dsh-headless.patch.yml 把它打开，运行时使用 dsh 网页 Models 页面
    保存的 API key。代理变量会被去掉：DeepSeek 的流式输出在某些代理后面会断。"""
    PERMISSION = ('permission_mode', 'read-only', [('read-only', '只读'), ('workspace-write', '可以改工作目录'), ('auto', '自动判断')])
    PROXY = ('HTTP_PROXY', 'HTTPS_PROXY', 'http_proxy', 'https_proxy', 'ALL_PROXY', 'all_proxy')

    @_cached(600)
    def catalog(self):
        # dsh 打包了各服务商的模型表；映射为 null 的档位是该模型不接受的。
        exe = shutil.which('dsh')
        if not exe: return []
        root = Path(os.path.realpath(exe)).parent
        while root != root.parent and not (root / 'node_modules').is_dir(): root = root.parent
        found = list((root / 'node_modules').glob('**/pi-ai/dist/providers/data/deepseek.json'))
        try: table = json.loads(found[0].read_text())
        except (IndexError, OSError, ValueError): return []
        return [{'id': m['id'], 'name': m.get('name') or m['id'],
                 'efforts': ['off', *dict.fromkeys(v for v in (m.get('thinkingLevelMap') or {}).values() if v)] if m.get('reasoning') else []}
                for api in table.values() for m in api.values() if m.get('type', 'chat') == 'chat']

    def sessions(self):
        out = []
        for d in sorted(Path('~/.dsh/sessions').expanduser().glob('*/session-*'), key=lambda d: d.stat().st_mtime, reverse=True)[:30]:
            cwd, title = self._head(d)
            out.append({'id': d.name, 'title': title, 'project': cwd or d.parent.name, 'path': str(d), 'updated': int(d.stat().st_mtime)})
        return out

    @staticmethod
    def _head(d):
        """会话的工作目录（它的第一条记录）和最新标题。日志是 zstd 压缩的；没有 zstd 工具时两者都留空，
        用文件夹名代替。"""
        log = d / 'session.v4.jsonl.zstd'
        if not (log.exists() and shutil.which('zstd')): return None, ''
        try: text = subprocess.run(['zstd', '-dc', str(log)], capture_output=True, timeout=10).stdout[:8_000_000].decode('utf-8', 'ignore')
        except (OSError, subprocess.SubprocessError): return None, ''
        cwd = re.search(r'"cwd":"([^"]*)"', text[:2000])
        titles = re.findall(r'"title":"([^"]*)"', text)
        return (cwd.group(1).replace(str(Path.home()), '~', 1) if cwd else None), (titles[-1] if titles else '')

    def run(self, prompt, images, on_phase, on_activity):
        c, timeout = self.conf, self.conf.get('timeout', 300)
        patch = Path(__file__).with_name('dsh-headless.patch.yml')
        # 在 dsh 里模型和思考档位属于 profile 配置，所以每次运行都带一个只用一次的 patch。profile 自己的默认
        # 档位是 "medium"，deepseek-flash 不接受；dsh 网页界面用的是 "high"。
        tmp = tempfile.NamedTemporaryFile('w', suffix='.yml', delete=False)
        tmp.write("- id: agent-default-model\n  config:\n    provider: deepseek-official\n"
                  f"    model: {c.get('model') or 'deepseek-flash'}\n    reasoningEffort: {c.get('effort') or 'high'}\n")
        tmp.close(); extra = ['--patch', tmp.name]
        cmd = ['dsh', '--profile', 'headless', '--patch', str(patch), *extra, '--json', *(['--session-id', c['session']] if c.get('session') else []),
               '--permission-mode', c.get('permission_mode') or 'read-only', prompt]
        env = {k: v for k, v in os.environ.items() if k not in self.PROXY}
        p, watchdog = self._spawn(cmd, timeout, env)
        reply, error = '', None
        for line in p.stdout:
            try: ev = json.loads(line)
            except ValueError: continue
            t = ev.get('type')
            if t == 'session' and not c.get('session'): c['session'] = ev.get('sessionId')   # 没给会话时 dsh 开了新会话
            if t == 'thinking': on_phase('思考中')
            elif t == 'text': on_phase('撰写回复')
            elif t and t.startswith('tool'):
                on_phase('调用工具'); on_activity('%s %s' % (ev.get('name') or ev.get('tool') or t, json.dumps(ev.get('input') or ev.get('args') or '', ensure_ascii=False)[:120]))
            elif t == 'final':
                reason = ev.get('reason') or {}
                if reason.get('kind') == 'error': error = (reason.get('error') or {}).get('message', 'dsh 出错')
                reply = ev.get('text') or ''
        try: self._finish(p, watchdog, timeout)
        except AdapterError:
            if error: raise AdapterError(error[:300])
            raise
        if error: raise AdapterError(error[:300])
        return reply.strip()


class Command(Adapter):
    """任何能接着一个会话往下说并打印回复的 CLI：一个带 {session} 和 {prompt} 的 argv 模板。
    回复是命令的 stdout，或者 "reply_file" 指定的文件（其中可以用 {out}，一个临时路径）。"""

    def run(self, prompt, images, on_phase, on_activity):
        c, timeout = self.conf, self.conf.get('timeout', 300)
        with tempfile.TemporaryDirectory() as t:
            out = str(Path(t) / 'out.md')
            fill = lambda s: s.replace('{session}', c.get('session', '')).replace('{prompt}', prompt).replace('{out}', out)
            argv = c['cmd'] if isinstance(c['cmd'], list) else shlex.split(c['cmd'])
            on_phase('处理中')
            p, watchdog = self._spawn([fill(a) for a in argv], timeout)
            stdout = p.stdout.read()
            self._finish(p, watchdog, timeout)
            if c.get('reply_file'):
                f = Path(fill(c['reply_file']))
                return f.read_text().strip() if f.exists() else ''
            return stdout.strip()


ADAPTERS = {'codex': Codex, 'claude-code': ClaudeCode, 'dsh': Dsh, 'command': Command}


def make(conf):
    if conf['type'] not in ADAPTERS: raise SystemExit(f"unknown adapter type {conf['type']!r}; known: {', '.join(ADAPTERS)}")
    return ADAPTERS[conf['type']](conf)


def _cwd(f):
    """会话记录里写的工作目录，主目录缩写成 ~。"""
    try:
        with f.open('rb') as fh: m = re.search(r'"cwd":"([^"]*)"', fh.read(200_000).decode('utf-8', 'ignore'))
    except OSError: return None
    return m.group(1).replace(str(Path.home()), '~', 1) if m else None


def _first_user_text(f):
    """会话记录里第一条用户消息，挑选会话时当作标题。"""
    try:
        with f.open() as fh:
            for i, line in enumerate(fh):
                if i > 200: break
                try: ev = json.loads(line)
                except ValueError: continue
                msg = ev.get('message') or ev.get('payload') or {}
                if (ev.get('type') == 'user' or msg.get('role') == 'user'):
                    content = msg.get('content')
                    text = content if isinstance(content, str) else ' '.join(
                        c.get('text', '') for c in content or [] if isinstance(c, dict) and c.get('type') in ('text', 'input_text'))
                    text = re.sub(r'<[^>]+>', ' ', text).strip()
                    if text and not text.startswith(('#', '<environment', 'Caveat')): return ' '.join(text.split())[:80]
    except OSError:
        pass
    return ''
