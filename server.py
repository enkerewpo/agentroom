"""Group chat between one person and several local agents.

Members, avatars and agent settings live in config.json (see config.example.json); the chat log, uploads and
avatars live in data/. Neither is part of the repository. CHAT_CONFIG and CHAT_DATA point elsewhere if needed.

An agent with an "adapter" section is driven by the server through adapters.py (Codex, Claude Code, or any CLI):
only its final reply is posted, and its progress shows as a one-line status. An agent without one is "external" and
takes part on its own through the HTTP API or mcp_chat.py. Tool calls and reasoning never enter the chat log.

Who answers (route()): everyone sees every message, but only the agents it is routed to start work. A message goes
to the members it @-mentions or the author it replies to; otherwise to the agent the person was just talking with;
otherwise one agent is picked by its "about" keywords ("大家怎么看" asks two). Acknowledgements like “好” go to no one,
agents answer each other only when @-mentioned, and an agent-to-agent exchange stops after max_agent_turns.

Run: python3 server.py   then open http://127.0.0.1:8791
"""
import hmac, json, os, queue, re, secrets, shutil, threading, time, uuid
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import adapters

HERE = Path(__file__).resolve().parent
DATA = Path(os.environ.get('CHAT_DATA', HERE / 'data')); DATA.mkdir(exist_ok=True)
LOG = DATA / 'chat.jsonl'
UPLOADS = DATA / 'uploads'; UPLOADS.mkdir(exist_ok=True)
AVATARS = DATA / 'avatars'
DIST = HERE / 'web' / 'dist'
CONF = json.loads(Path(os.environ.get('CHAT_CONFIG', HERE / 'config.json')).read_text())
MEMBERS = {m['id']: m for m in CONF['members']}
for m in MEMBERS.values():   # older configs named the Codex settings "codex"
    if m.get('codex') and not m.get('adapter'): m['adapter'] = dict(m['codex'], type='codex')
HUMAN = next(k for k, m in MEMBERS.items() if m.get('human'))
AGENTS = tuple(k for k, m in MEMBERS.items() if not m.get('human'))
SYSTEM = 'system'
RECEIVED = '已收到消息'   # status of an external agent between a message routed to it and its answer
MEDIA = {'.png': 'image/png', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.webp': 'image/webp', '.gif': 'image/gif',
         '.mp4': 'video/mp4', '.webm': 'video/webm', '.mov': 'video/quicktime'}
MAX_UPLOAD = 500 << 20
THUMBS = UPLOADS / 'thumbs'; THUMBS.mkdir(exist_ok=True)
# Remote access (the ssh tunnel to a public server) needs the PIN in config.json; local agents on 127.0.0.1 do not.
SESS_FILE = DATA / 'sessions.json'
SESSIONS = set(json.loads(SESS_FILE.read_text())) if SESS_FILE.exists() else set()
FAILS = {}   # ip -> (count, first_fail_time)


def pin_ok(ip, pin):
    recent = sum(n for n, t in FAILS.values() if time.time() - t < 3600)
    if recent >= 30: return False
    n, t0 = FAILS.get(ip, (0, 0))
    if n >= 5 and time.time() - t0 < 600: return False
    if hmac.compare_digest(str(pin), str(CONF.get('pin', ''))) and CONF.get('pin'):
        FAILS.pop(ip, None); return True
    FAILS[ip] = (n + 1 if time.time() - t0 < 600 else 1, t0 if n and time.time() - t0 < 600 else time.time())
    return False


lock = threading.Lock()
status = {a: {'busy': False, 'phase': '', 'since': 0} for a in AGENTS}
# What each agent is doing right now (files read, commands run). Shown live on the page, never written to the chat log.
activity = {a: deque(maxlen=8) for a in AGENTS}
queues = {a: queue.Queue() for a in AGENTS if MEMBERS[a].get('adapter')}
runners = {a: adapters.make(MEMBERS[a]['adapter']) for a in queues}
EMOJI_ONLY = re.compile(r'^[\U0001F300-\U0001FAFF☀-➿️‍]{1,8}$')
LOCAL_MEDIA = re.compile(r'!\[[^\]]*\]\(((?:/|~/)[^)\s]+)\)')


def act(who, text):
    activity[who].append({'ts': time.strftime('%H:%M:%S'), 'text': text[:160]})


def events():
    return [json.loads(l) for l in LOG.read_text().splitlines() if l.strip()] if LOG.exists() else []


def state():
    msgs, by_id = [], {}
    for e in events():
        if e.get('type', 'msg') == 'msg':
            m = dict(e, reactions={}); msgs.append(m); by_id[m['id']] = m
        elif e['type'] == 'react' and e['target'] in by_id:
            r = by_id[e['target']]['reactions']
            if e['who'] in AGENTS:   # an agent keeps at most one emoji per message; a new one replaces the old
                for k in [k for k, v in r.items() if e['who'] in v and k != e['emoji']]:
                    r[k].remove(e['who'])
            who = r.setdefault(e['emoji'], [])
            who.remove(e['who']) if e['who'] in who else who.append(e['who'])
            for k in [k for k, v in r.items() if not v]: del r[k]
    return msgs


def append(e):
    with LOG.open('a') as f: f.write(json.dumps(e, ensure_ascii=False) + '\n')


def mentions(text):
    return sorted({k for k, m in MEMBERS.items()
                   if any(re.search('@' + re.escape(x) + r'(?![A-Za-z0-9_])', text, re.I) for x in {k, m['name']})})


def store(src, ext):
    """Copy an uploaded or local media file into data/uploads and return its URL."""
    name = uuid.uuid4().hex[:12] + ext
    with (UPLOADS / name).open('wb') as f: shutil.copyfileobj(src, f)
    return 'uploads/' + name


def thumb(f):
    """A 1280-pixel JPEG of an uploaded image, made on first request; the chat list loads it instead of the original.
    Without Pillow, or for GIFs and videos, the original is used."""
    t = THUMBS / (f.stem + '.jpg')
    if t.is_file(): return t
    if f.suffix.lower() not in ('.png', '.jpg', '.jpeg', '.webp'): return f
    try:
        from PIL import Image, ImageOps
        im = ImageOps.exif_transpose(Image.open(f))
        if im.mode in ('RGBA', 'LA', 'P'):
            im = im.convert('RGBA'); bg = Image.new('RGB', im.size, 'white'); bg.paste(im, mask=im.split()[-1]); im = bg
        im = im.convert('RGB'); im.thumbnail((1280, 1280))
        im.save(t, 'JPEG', quality=82, optimize=True, progressive=True)
        return t
    except Exception:
        return f


def pull_local_media(text):
    """Turn agent-written ![caption](/local/file.png) into attachments, so agents can show local images and videos."""
    urls = []
    def sub(m):
        p = Path(m.group(1)).expanduser()
        if p.suffix.lower() not in MEDIA or not p.is_file() or p.stat().st_size > MAX_UPLOAD: return m.group(0)
        with p.open('rb') as f: urls.append(store(f, p.suffix.lower()))
        return ''
    return LOCAL_MEDIA.sub(sub, text).strip(), urls


ACK = re.compile(r'^(好+|好的|好吧|嗯+|哦+|收到|ok|okay|行|可以|谢谢.{0,4}|哈+|[!！?？。.~～\s]|' + EMOJI_ONLY.pattern[1:-1] + ')+$', re.I)
EVERYONE = re.compile(r'大家|你们|各位|都说说')


def route(who, text, mentioned, reply_to=None, to=None, msgs=None):
    """Which agents should start work on this message, and why (shown to the sender before sending)."""
    msgs = state() if msgs is None else msgs
    by_id = {m['id']: m for m in msgs}
    if to is not None: return [a for a in to if a in AGENTS and a != who], '指定'
    if mentioned: return [a for a in mentioned if a in AGENTS and a != who], '点名'
    if reply_to in by_id and by_id[reply_to]['who'] in AGENTS and by_id[reply_to]['who'] != who:
        return [by_id[reply_to]['who']], '回复'
    if who != HUMAN: return [], ''   # agents answer each other only when addressed
    if ACK.match(text.strip()): return [], '不需要回复'
    if EVERYONE.search(text): return list(AGENTS[:CONF.get('everyone_limit', 2)]), '问大家'
    for m in reversed(msgs[-8:]):   # the agent the person was just talking with keeps the floor for a while
        if time.time() - m.get('at', 0) > CONF.get('follow_seconds', 600): break
        if m['who'] in AGENTS: return [m['who']], '接着聊'
    words = re.findall(r'\w+', text.lower())
    score = {a: sum(w in text.lower() for w in MEMBERS[a].get('about_keywords', [])) for a in AGENTS}
    best = max(AGENTS, key=lambda a: score[a])
    if score[best] == 0: best = CONF.get('default_agent', AGENTS[0]) if words else None
    return ([best], '按擅长挑选') if best else ([], '')


def agent_turns(msgs):
    """How many agent messages have followed each other since the person last spoke."""
    n = 0
    for m in reversed(msgs):
        if m['who'] == HUMAN: break
        if m['who'] in AGENTS: n += 1
    return n


def post(who, text, images=(), reply_to=None, to=None):
    images = list(images)
    if who in AGENTS:
        text, extra = pull_local_media(text); images += extra
    with lock:
        msgs = state()
        m = {'type': 'msg', 'id': len(msgs) + 1, 'who': who, 'text': text.strip(), 'ts': time.strftime('%H:%M'),
             'day': time.strftime('%Y-%m-%d'), 'at': time.time(), 'mentions': mentions(text), 'images': images}
        if reply_to: m['reply_to'] = int(reply_to)
        targets, why = route(who, text, m['mentions'], m.get('reply_to'), to, msgs)
        if who in AGENTS and agent_turns(msgs) + 1 >= CONF.get('max_agent_turns', 4): targets, why = [], '对话轮数到上限'
        if targets: m['routed'] = {'to': targets, 'why': why}
        append(m)
    for a in targets:
        if a in queues: queues[a].put(m)
        else: status[a] = {'busy': True, 'phase': RECEIVED, 'since': time.time()}
    return m


def react(target, emoji, who):
    with lock: append({'type': 'react', 'target': int(target), 'emoji': emoji, 'who': who, 'ts': time.strftime('%H:%M')})


INSTRUCTIONS = ('（以 {name} 身份简短回复，只读不改文件。需要某人回应时写 @名字。只表示同意或收到时，可以只回一个 emoji，'
                '它会作为对这条消息的表情回应。要给群里看本机的图片或视频时，在回复里写 ![说明](文件绝对路径)，它会作为附件发出。'
                '你的最终回复会自动发到群里。）')


def worker(a):
    """One thread per adapter-driven agent: its messages are answered strictly in order, one run at a time."""
    ad, conf, name = runners[a], MEMBERS[a]['adapter'], MEMBERS[a]['name']
    names = lambda w: MEMBERS.get(w, {}).get('name', w)
    while True:
        batch = [queues[a].get()]
        while not queues[a].empty(): batch.append(queues[a].get())   # answer a backlog once, not message by message
        m = batch[-1]
        media = [str(UPLOADS / Path(u).name) for b in batch for u in b.get('images') or []]
        by_id = {x['id']: x for x in state()}
        def line(b):
            r = by_id.get(b.get('reply_to'))
            quote = f"（回复第 {r['id']} 条 {names(r['who'])}：{r['text'][:60]}）" if r else ''
            return f"[群聊第 {b['id']} 条, {names(b['who'])}]{quote} {b['text']}"
        prompt = '\n'.join(map(line, batch)) + '\n\n' + conf.get('instructions', INSTRUCTIONS).format(name=name)
        # Light chat goes to a faster model; anything matching deep_pattern (or long) gets the main one.
        deep = len(prompt) > 400 or (conf.get('deep_pattern') and re.search(conf['deep_pattern'], prompt))
        ad.conf = dict(conf, model=conf.get('model') if deep else conf.get('chat_model', conf.get('model')),
                       effort=conf.get('deep_effort', 'medium') if deep else conf.get('effort', 'low'))
        pics = [p for p in media if MEDIA.get(Path(p).suffix, '').startswith('image/')]
        if pics and not ad.sees_images: prompt += '\n（附图在本机：' + '，'.join(pics) + '，需要时打开查看。）'
        elif pics: prompt += f'\n（这条消息附了 {len(pics)} 张图片，已随消息发给你。）'
        if len(pics) < len(media): prompt += f'\n（另有 {len(media) - len(pics)} 个视频，你看不到内容。）'
        status[a] = {'busy': True, 'phase': '思考中', 'since': time.time()}
        activity[a].clear()
        try:
            reply = ad.run(prompt, pics if ad.sees_images else [], lambda ph: status[a].update(phase=ph), lambda t: act(a, t))
            reply = re.sub(r'^\s*\[' + re.escape(name) + r'\]\s*', '', reply, flags=re.I).strip()
            if EMOJI_ONLY.match(reply): react(m['id'], reply, a)
            elif reply and reply != '（略）': post(a, reply)
            elif not reply: post(SYSTEM, f'{name} 这次没有给出回复')
        except adapters.AdapterError as e:
            post(SYSTEM, f'{name}：{e}')
        except Exception as e:
            post(SYSTEM, f'{name} 调用失败: {e}')
        finally:
            more = not queues[a].empty()
            status[a] = {'busy': more, 'phase': '排队中' if more else '', 'since': time.time()}


class Body:
    """The first n bytes of a request body, read in chunks so a large video never sits in memory whole."""
    def __init__(self, f, n): self.f, self.left = f, n

    def read(self, k=1 << 20):
        b = self.f.read(min(k if k > 0 else 1 << 20, self.left)); self.left -= len(b); return b


class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass

    def send(self, code, body, ctype='application/json; charset=utf-8', headers=()):
        b = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code); self.send_header('Content-Type', ctype); self.send_header('Content-Length', len(b))
        for k, v in headers: self.send_header(k, v)
        self.send_header('Cache-Control', 'no-store')
        self.end_headers(); self.wfile.write(b)

    remote = False   # True on the port the ssh tunnel forwards to: every request there needs the PIN session

    def ip(self):
        return (self.headers.get('X-Real-IP') if self.remote else None) or self.client_address[0]

    def local(self):
        return not self.remote and self.client_address[0] == '127.0.0.1'

    def authed(self):
        if self.local(): return True
        m = re.search(r'gc_session=([0-9a-f]+)', self.headers.get('Cookie', ''))
        return bool(m and m.group(1) in SESSIONS)

    def send_file(self, f):
        """Serve a media file with Range support: Safari on iOS only plays video that way."""
        size = f.stat().st_size
        start, end = 0, size - 1
        r = re.match(r'bytes=(\d*)-(\d*)', self.headers.get('Range', ''))
        if r and (r.group(1) or r.group(2)):
            start, end = (int(r.group(1)), min(int(r.group(2) or end), end)) if r.group(1) else (max(0, size - int(r.group(2))), end)
        self.send_response(206 if r else 200)
        self.send_header('Content-Type', MEDIA.get(f.suffix.lower(), 'application/octet-stream'))
        self.send_header('Accept-Ranges', 'bytes'); self.send_header('Content-Length', end - start + 1)
        self.send_header('Cache-Control', 'private, max-age=31536000, immutable')
        if r: self.send_header('Content-Range', f'bytes {start}-{end}/{size}')
        self.end_headers()
        with f.open('rb') as src:
            src.seek(start); left = end - start + 1
            while left > 0 and (chunk := src.read(min(left, 1 << 20))):
                self.wfile.write(chunk); left -= len(chunk)

    def do_GET(self):
        path = self.path.split('?')[0]
        if path.startswith(('/api/', '/uploads/', '/avatars/')) and not self.authed(): return self.send(401, {'error': 'login'})
        if path == '/api/state':
            # An external agent may read a message and decide not to answer; don't show it as busy forever.
            for a in AGENTS:
                if status[a]['busy'] and status[a]['phase'] == RECEIVED and time.time() - status[a]['since'] > 120:
                    status[a] = {'busy': False, 'phase': '', 'since': time.time()}
            members = [{'id': k, 'name': m['name'], 'human': bool(m.get('human')), 'driven': k in queues,
                        'adapter': (m.get('adapter') or {}).get('type'),
                        'avatar': 'avatars/' + m['avatar'] if m.get('avatar') else None} for k, m in MEMBERS.items()]
            return self.send(200, {'title': CONF.get('title', '群聊'), 'members': members, 'messages': state(), 'status': status,
                                   'activity': {a: list(v) for a, v in activity.items()}, 'now': time.time()})
        if path == '/api/route':   # who would be asked if the person sent this now; the composer shows it
            from urllib.parse import parse_qs, urlparse
            q = {k: v[0] for k, v in parse_qs(urlparse(self.path).query).items()}
            text = q.get('text', '')
            targets, why = route(HUMAN, text, mentions(text), int(q['reply_to']) if q.get('reply_to') else None)
            return self.send(200, {'to': targets, 'why': why})
        if path.startswith(('/uploads/', '/avatars/')):
            f = (UPLOADS if path.startswith('/uploads/') else AVATARS) / Path(path).name
            if not (f.is_file() and f.suffix.lower() in MEDIA): return self.send(404, {})
            return self.send_file(thumb(f) if self.path.endswith('?thumb') else f)
        p = DIST / (path.lstrip('/') or 'index.html')
        if not p.is_file(): p = DIST / 'index.html'
        types = {'.html': 'text/html', '.js': 'text/javascript', '.css': 'text/css', '.svg': 'image/svg+xml', '.woff2': 'font/woff2', '.png': 'image/png'}
        self.send(200, p.read_bytes(), types.get(p.suffix, 'application/octet-stream') + '; charset=utf-8')

    def do_POST(self):
        n = int(self.headers.get('Content-Length') or 0)
        if self.path == '/api/upload':   # raw file body; its type comes from Content-Type
            if not self.authed(): return self.send(401, {'error': 'login'})
            ext = {v: k for k, v in MEDIA.items() if k != '.jpeg'}.get(self.headers.get('Content-Type', '').split(';')[0])
            if not ext or n > MAX_UPLOAD: return self.send(400, {'error': '只支持 500 MB 以内的图片和视频'})
            return self.send(200, {'url': store(Body(self.rfile, n), ext)})
        d = json.loads(self.rfile.read(n) or b'{}')
        if self.path == '/api/login':
            if not pin_ok(self.ip(), d.get('pin', '')): return self.send(403, {'error': 'pin'})
            tok = secrets.token_hex(16); SESSIONS.add(tok); SESS_FILE.write_text(json.dumps(sorted(SESSIONS)))
            cookie = f'gc_session={tok}; HttpOnly; SameSite=Strict; Max-Age=2592000; Path=/' + ('; Secure' if self.remote else '')
            return self.send(200, {}, headers=[('Set-Cookie', cookie)])
        if not self.authed(): return self.send(401, {'error': 'login'})
        who = d.get('who', HUMAN)
        if not self.local() and who != HUMAN: return self.send(403, {'error': 'remote clients post as the human member only'})
        if who not in MEMBERS: return self.send(400, {'error': 'who'})
        if self.path == '/api/send':
            images = [u for u in d.get('images') or [] if re.fullmatch(r'uploads/[0-9a-f]{12}\.\w+', u)]
            if who in AGENTS:   # local agents may also attach files by path
                text, extra = pull_local_media(''.join('![](%s)' % p for p in d.get('files') or []))
                images += extra
                if text: return self.send(400, {'error': '附件不存在或格式不支持: ' + text})
            if not (d.get('text', '').strip() or images) or who in queues: return self.send(400, {'error': 'empty'})
            if who in AGENTS: status[who] = {'busy': False, 'phase': '', 'since': time.time()}
            to = d.get('to') if isinstance(d.get('to'), list) else None
            return self.send(200, post(who, d.get('text', ''), images, d.get('reply_to'), to))
        if self.path == '/api/react' and d.get('emoji') and d.get('target'):
            react(d['target'], d['emoji'], who)
            if who in AGENTS and status[who]['phase'] == RECEIVED: status[who] = {'busy': False, 'phase': '', 'since': time.time()}   # an emoji is an answer
            return self.send(200, {})
        if self.path == '/api/cancel' and who == HUMAN and d.get('agent') in runners:   # stop that agent's current run
            while not queues[d['agent']].empty(): queues[d['agent']].get()
            runners[d['agent']].cancel(); return self.send(200, {})
        if self.path == '/api/activity' and who in AGENTS and d.get('text'):
            act(who, d['text']); return self.send(200, {})
        if self.path == '/api/status' and who in AGENTS:
            status[who] = {'busy': bool(d.get('busy')), 'phase': d.get('phase', ''), 'since': time.time()}
            if not d.get('busy'): activity[who].clear()
            return self.send(200, {})
        self.send(400, {'error': 'bad request'})


if __name__ == '__main__':
    for a in queues: threading.Thread(target=worker, args=(a,), daemon=True).start()
    if CONF.get('remote_port'):   # the ssh reverse tunnel to the public server lands here
        R = type('R', (H,), {'remote': True})
        threading.Thread(target=ThreadingHTTPServer(('127.0.0.1', CONF['remote_port']), R).serve_forever, daemon=True).start()
    ThreadingHTTPServer(('127.0.0.1', CONF.get('port', 8791)), H).serve_forever()
