"""Adapters: how the chat server hands a message to one kind of local agent and gets its reply back.

Every adapter does the same four things, so the server and the page treat all agents alike:
  sessions()  list the agent's existing sessions on this machine, for join.py to pick from
  run()       deliver one prompt (plus image paths) into the configured session and block until the reply
  on_phase / on_activity callbacks report a coarse status ("思考中") and one-line actions ("执行 rg ...") while it works
  cancel()    stop the run in progress

Agents' tool calls and reasoning only ever reach the live status line; the chat log gets the final reply only.
An agent with no adapter is "external": it joins on its own through the HTTP API or mcp_chat.py.
"""
import functools, json, os, re, shlex, shutil, signal, subprocess, tempfile, threading, time
from pathlib import Path


def _cached(seconds):
    """Remember a method's result for a while: catalogs come from files and CLI help that rarely change."""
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
    sees_images = False   # whether run() passes images to the model itself (otherwise their paths go into the prompt)

    def catalog(self):
        """The models this CLI offers, read from the CLI's own data: [{'id', 'name', 'efforts'}]. Any other name the
        CLI accepts still works; config may add `models` and `efforts` for CLIs that publish no list."""
        return []

    def models_hint(self):
        return [m for m in dict.fromkeys([*self.conf.get('models', []), self.conf.get('model'), self.conf.get('chat_model'),
                                          *(m['id'] for m in self.catalog())]) if m]

    def efforts(self, model=None):
        """Thinking levels for one model, or every level any model takes when the model is unknown."""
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
        """Kill the CLI and everything it started: a child left holding the output pipe would keep run() waiting.
        The CLI runs in its own process group (start_new_session), so this never reaches the chat server."""
        if self.proc and self.proc.poll() is None:
            try: os.killpg(self.proc.pid, signal.SIGKILL)
            except ProcessLookupError: pass

    def _spawn(self, cmd, timeout, env=None):
        """Start the agent's CLI; a watchdog kills it if the model service stalls."""
        self.cancelled = False
        self.proc = subprocess.Popen(cmd, cwd=self.conf.get('cwd') or None, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, text=True, start_new_session=True, env=env)
        watchdog = threading.Timer(timeout, self._kill); watchdog.start()
        return self.proc, watchdog

    def _finish(self, p, watchdog, timeout):
        p.wait(); watchdog.cancel()
        if self.cancelled: raise AdapterError('已取消')
        if p.returncode and p.returncode < 0: raise AdapterError(f'{timeout // 60} 分钟内没有回复，已停止')
        if p.returncode: raise AdapterError((p.stderr.read() or '').strip()[-300:] or f'退出码 {p.returncode}')


class Codex(Adapter):
    """OpenAI Codex CLI: `codex exec resume <session> --json`; the last agent message is written to a file with -o."""
    sees_images = True

    @_cached(600)
    def catalog(self):
        # The CLI keeps the list of models the signed-in account can use here; hidden ones are internal.
        try: ms = json.loads(Path('~/.codex/models_cache.json').expanduser().read_text())['models']
        except (OSError, ValueError, KeyError): return []
        return [{'id': m['slug'], 'name': m.get('display_name') or m['slug'],
                 'efforts': [e['effort'] for e in m.get('supported_reasoning_levels') or []]} for m in ms if m.get('visibility') != 'hide']
    PHASES = {'reasoning': '思考中', 'command_execution': '查阅文件', 'file_change': '修改文件', 'mcp_tool_call': '调用工具',
              'web_search': '查阅资料', 'agent_message': '撰写回复'}

    def sessions(self):
        names = {}   # thread names the user gave (or Codex generated), latest wins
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
            cmd = ['codex', 'exec', 'resume', c['session'], '--json', *[x for p in images for x in ('-i', p)],
                   '-c', f'model_reasoning_effort="{c.get("effort", "low")}"', '-c', f'sandbox_mode="{c.get("sandbox", "read-only")}"',
                   '--skip-git-repo-check', '-o', str(out), prompt]
            if c.get('model'): cmd[4:4] = ['-m', c['model']]
            p, watchdog = self._spawn(cmd, timeout)
            for line in p.stdout:
                try: ev = json.loads(line)
                except ValueError: continue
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
        return re.sub(r'\n*:codex-[\w-]+\{[^}]*\}', '', reply).strip()   # Codex UI directives are not chat text


class ClaudeCode(Adapter):
    """Anthropic Claude Code CLI: `claude -p --resume <session> --output-format stream-json`.
    It has no image flag, so image paths go into the prompt and Claude opens them with its Read tool."""

    @_cached(600)
    def catalog(self):
        # Claude Code publishes no model list: take the aliases and effort levels its --help names, plus the full model
        # ids recent local sessions actually ran on.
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
            # Claude Code records the session's own title (one the user set, else one it generated) and its working directory.
            with f.open('rb') as fh:
                fh.seek(max(0, f.stat().st_size - 400_000)); tail = fh.read().decode('utf-8', 'ignore')
            titles = re.findall(r'"customTitle":"([^"]*)"', tail) or re.findall(r'"aiTitle":"([^"]*)"', tail)
            out.append({'id': f.stem, 'title': titles[-1] if titles else _first_user_text(f), 'path': str(f), 'updated': int(f.stat().st_mtime),
                        'project': _cwd(f) or f.parent.name})
        return out

    def run(self, prompt, images, on_phase, on_activity):
        c, timeout = self.conf, self.conf.get('timeout', 300)
        cmd = ['claude', '-p', '--resume', c['session'], '--output-format', 'stream-json', '--verbose',
               '--permission-mode', c.get('permission_mode', 'plan'), *c.get('args', []), prompt]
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
    """DeepSeek Harness: `dsh --profile headless --json --session-id <id>`; the final event carries the reply text.
    The headless profile ships with its credentials plugin off, so dsh-headless.patch.yml turns it on and runs use the
    API key saved on the dsh web Models page. Proxy variables are dropped: DeepSeek's stream breaks behind some proxies."""
    PROXY = ('HTTP_PROXY', 'HTTPS_PROXY', 'http_proxy', 'https_proxy', 'ALL_PROXY', 'all_proxy')

    @_cached(600)
    def catalog(self):
        # dsh bundles its providers' model tables; a level mapped to null is one the model does not take.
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
        """A session's working directory (its first record) and latest title. The log is zstd-compressed; without the
        zstd tool both stay empty and the folder name stands in."""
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
        # Model and thinking level are profile config in dsh, so each run gets a one-run patch. The profile's own default
        # effort is "medium", which deepseek-flash rejects; "high" is what the dsh web UI uses.
        tmp = tempfile.NamedTemporaryFile('w', suffix='.yml', delete=False)
        tmp.write("- id: agent-default-model\n  config:\n    provider: deepseek-official\n"
                  f"    model: {c.get('model') or 'deepseek-flash'}\n    reasoningEffort: {c.get('effort') or 'high'}\n")
        tmp.close(); extra = ['--patch', tmp.name]
        cmd = ['dsh', '--profile', 'headless', '--patch', str(patch), *extra, '--json', *(['--session-id', c['session']] if c.get('session') else []),
               *(['--permission-mode', c['permission_mode']] if c.get('permission_mode') else []), prompt]
        env = {k: v for k, v in os.environ.items() if k not in self.PROXY}
        p, watchdog = self._spawn(cmd, timeout, env)
        reply, error = '', None
        for line in p.stdout:
            try: ev = json.loads(line)
            except ValueError: continue
            t = ev.get('type')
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
    """Any CLI that can continue a session and print its reply: an argv template with {session} and {prompt}.
    The reply is the command's stdout, or the file named by "reply_file" (which may use {out}, a temp path)."""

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
    """The working directory a transcript records, home shortened to ~."""
    try:
        with f.open('rb') as fh: m = re.search(r'"cwd":"([^"]*)"', fh.read(200_000).decode('utf-8', 'ignore'))
    except OSError: return None
    return m.group(1).replace(str(Path.home()), '~', 1) if m else None


def _first_user_text(f):
    """The first user message of a session transcript, as a title for picking it."""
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
