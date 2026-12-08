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
import hmac, io, json, os, queue, re, secrets, shutil, threading, time, urllib.parse, urllib.request, uuid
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
CONF_PATH = Path(os.environ.get('CHAT_CONFIG', HERE / 'config.json'))
CONF = json.loads(CONF_PATH.read_text())
MEMBERS = {m['id']: m for m in CONF['members']}
for m in MEMBERS.values():   # older configs named the Codex settings "codex"
    if m.get('codex') and not m.get('adapter'): m['adapter'] = dict(m.pop('codex'), type='codex')
HUMAN = next(k for k, m in MEMBERS.items() if m.get('human'))
AGENTS = [k for k, m in MEMBERS.items() if not m.get('human')]   # changes when members are added or removed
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
# Role, model and thinking level changed at run time (by the person, or an agent for its own role) are kept apart
# from config.json, in data/members.json, and win over the config values.
SHARED = DATA / 'shared'; SHARED.mkdir(exist_ok=True)   # the one directory all members may write, for handing files over
# House rules every agent gets with each message; editable in the settings dialog ("rules" in config.json).
RULES = """1. 只在被叫到时回复；先给结论，简短，不确定就说不确定，不编造事实和数据。
2. 按各自角色分工；别人正在做的事不要重复做；需要别人帮忙时 @ 对方，并说清要什么、给什么材料。
3. 文件：各自在自己的工作目录里工作；共享目录 {shared} 用来交换文件，产出放在这里，并在群里给出完整路径；不改、不删别人工作目录里的文件；附图或视频用 ![说明](绝对路径)。
4. 不泄露密钥、口令和私人信息；不对外发消息、不推送代码、不花钱，除非用户在群里明确要求。
5. 改别人的角色、模型、思考强度前，在群里说明理由；用户的决定优先。"""
BOARD_FILE = DATA / 'board.json'   # the room's board: one picture, a title and a note, shown beside the chat
board = json.loads(BOARD_FILE.read_text()) if BOARD_FILE.exists() else {}


def set_board(who, title=None, text=None, image=None, clear=False):
    """Replace the board's fields that are given; an agent passes a local image path, the person an upload URL."""
    global board
    if clear: board = {}
    else:
        if image and not str(image).startswith('uploads/'):
            _, urls = pull_local_media('![](%s)' % image)
            image = urls[0] if urls else None
        new = {k: v for k, v in (('title', title), ('text', text), ('image', image)) if v is not None}
        board = dict(board, **new, by=who, at=time.strftime('%m-%d %H:%M'))
    BOARD_FILE.write_text(json.dumps(board, ensure_ascii=False, indent=1))
    return board


OVERRIDES_FILE = DATA / 'members.json'
overrides = json.loads(OVERRIDES_FILE.read_text()) if OVERRIDES_FILE.exists() else {}


def setting(a, key):
    """Current value of role / model / effort for member a: run-time override, else config."""
    o = overrides.get(a, {})
    if key in o: return o[key]
    return MEMBERS[a].get('role') if key == 'role' else (MEMBERS[a].get('adapter') or {}).get(key)


def shown(k):
    """The name a member goes by in the chat: a nickname set with /昵称, else the configured name."""
    return (setting(k, 'nick') or MEMBERS[k]['name']) if k in MEMBERS else k


def aliases(k):
    """Every name that refers to member k in an @ or a command: id, configured name and nickname."""
    return {k, MEMBERS[k]['name'], setting(k, 'nick')} - {None}


def save_conf():
    CONF['members'] = list(MEMBERS.values())
    CONF_PATH.write_text(json.dumps(CONF, ensure_ascii=False, indent=1))


def add_member(spec):
    """Add an agent while the chat runs; it is saved to config.json and starts answering right away."""
    mid = re.sub(r'\W+', '-', spec.get('id') or spec['name']).strip('-').lower() or uuid.uuid4().hex[:6]
    if mid in MEMBERS: raise ValueError(f'已有成员 {mid}')
    m = {'id': mid, 'name': spec['name'].strip()}
    for k in ('avatar', 'role', 'about_keywords'):
        if spec.get(k): m[k] = spec[k]
    if spec.get('adapter', {}).get('type'): m['adapter'] = spec['adapter']
    if m.get('adapter'): adapters.make(m['adapter'])   # fail early on an unknown type
    with lock:
        MEMBERS[mid] = m; AGENTS.append(mid)
        status[mid] = {'busy': False, 'phase': '', 'since': 0}; activity[mid] = deque(maxlen=8)
        if m.get('adapter'):
            queues[mid] = queue.Queue(); runners[mid] = adapters.make(m['adapter'])
            threading.Thread(target=worker, args=(mid,), daemon=True).start()
        save_conf()
    return m


def remove_member(mid):
    """Remove an agent; its past messages keep its name and avatar (kept under former_members)."""
    with lock:
        m = MEMBERS.pop(mid); AGENTS.remove(mid)
        if mid in runners:
            runners.pop(mid).cancel(); queues.pop(mid).put(None)
        status.pop(mid, None); activity.pop(mid, None)
        CONF.setdefault('former_members', []).append({k: m[k] for k in ('id', 'name', 'avatar') if k in m})
        save_conf()
    return m


def set_setting(a, key, value):
    overrides.setdefault(a, {})
    if value in (None, '', '自动', 'auto'): overrides[a].pop(key, None)
    else: overrides[a][key] = value
    OVERRIDES_FILE.write_text(json.dumps(overrides, ensure_ascii=False, indent=1))


def act(who, text):
    activity[who].append({'ts': time.strftime('%H:%M:%S'), 'text': text[:160]})


def events():
    return [json.loads(l) for l in LOG.read_text().splitlines() if l.strip()] if LOG.exists() else []


def state():
    msgs, by_id = [], {}
    for e in events():
        if e.get('type', 'msg') == 'msg':
            m = dict(e, reactions={}); msgs.append(m); by_id[m['id']] = m
        elif e['type'] == 'route' and e['target'] in by_id:   # who a message was dispatched to, decided after it was posted
            by_id[e['target']]['routed'] = {'to': e['to'], 'why': e['why']}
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


def plain(text):
    """Text without code spans and blocks, where an @name is an example, not an address."""
    return re.sub(r'```.*?```|`[^`]*`', ' ', text, flags=re.S)


def mentions(text):
    text = plain(text)
    return sorted({k for k, m in MEMBERS.items()
                   if any(re.search('@' + re.escape(x) + r'(?![A-Za-z0-9_])', text, re.I) for x in aliases(k))})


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


REMOTE_IMAGE = re.compile(r'(!\[[^\]]*\]\()(https?://[^)\s]+)(\))')
IMAGE_TYPES = {v: k for k, v in MEDIA.items() if v.startswith('image/')}


def cache_remote_images(text):
    """Store remote images an agent links to and point the message at our copies: phones in mainland China often
    cannot reach the original hosts, and links rot. A link that fails to download is left as it is."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    def sub(m):
        try:
            # Hosts with hotlink protection refuse a request without a Referer; their own origin passes.
            u = urllib.parse.urlsplit(m.group(2))
            req = urllib.request.Request(m.group(2), headers={'User-Agent': 'Mozilla/5.0', 'Referer': f'{u.scheme}://{u.netloc}/'})
            with opener.open(req, timeout=15) as r:
                ext = IMAGE_TYPES.get(r.headers.get_content_type())
                data = r.read((20 << 20) + 1)
            if not ext or len(data) > 20 << 20: return m.group(0)
            return m.group(1) + store(io.BytesIO(data), ext) + m.group(3)
        except (OSError, ValueError):
            return m.group(0)
    return REMOTE_IMAGE.sub(sub, text)


ACK = re.compile(r'^(好+|好的|好吧|嗯+|哦+|收到|ok|okay|行|可以|谢谢.{0,4}|哈+|[!！?？。.~～\s]|' + EMOJI_ONLY.pattern[1:-1] + ')+$', re.I)
EVERYONE = re.compile(r'大家|你们|各位|都说说')


# External agent -> time of its last request; agents the server drives are always online. A restart counts as a
# sign of life, so a restart does not mark every external agent offline until its next heartbeat.
last_seen = {a: time.time() for a in AGENTS}


def online(a):
    return a in runners or time.time() - last_seen.get(a, 0) < CONF.get('presence_seconds', 600)


DISPATCH = '判断中'   # route() result meaning: let the dispatcher model decide, after the message is posted


def route(who, text, mentioned, reply_to=None, to=None, msgs=None):
    """Which agents should start work on this message, and why (shown to the sender before sending)."""
    msgs = state() if msgs is None else msgs
    by_id = {m['id']: m for m in msgs}
    if to is not None: return [a for a in to if a in AGENTS and a != who], '指定'
    if who == HUMAN and re.search(r'@(all|所有人|全体|大家)(?![A-Za-z0-9_])', plain(text), re.I):   # only the person may wake everyone
        return [a for a in AGENTS if a != who and online(a)], '@所有人'
    if mentioned: return [a for a in mentioned if a in AGENTS and a != who], '点名'
    # Starting a message with someone's name ("claude 你怎么…") addresses them as surely as an @.
    lead = next((a for a in AGENTS if a != who and re.match(r'\s*(' + '|'.join(map(re.escape, aliases(a))) + r')(?![A-Za-z0-9_])', text, re.I)), None)
    if lead: return [lead], '点名'
    if reply_to in by_id and by_id[reply_to]['who'] in AGENTS and by_id[reply_to]['who'] != who:
        return [by_id[reply_to]['who']], '回复'
    if who != HUMAN:   # agents answer each other only when addressed, and an answer goes back to the agent that asked
        asked = next((m for m in reversed(msgs[-20:]) if who in (m.get('routed') or {}).get('to', [])), None)
        if asked and asked['who'] in AGENTS and asked['who'] != who: return [asked['who']], '回复'
        return [], ''
    if ACK.match(text.strip()): return [], '不需要回复'
    live = [a for a in AGENTS if online(a)]   # an agent that is not listening would leave the message unanswered
    if not live: return [], '没有在线的成员'
    if EVERYONE.search(text): return live[:CONF.get('everyone_limit', 2)], '问大家'
    # The agent the person's last message went to keeps the floor for a while; an agent that merely posted in between
    # (a report, a daily digest) does not take it over.
    for m in reversed(msgs[-12:]):
        if time.time() - m.get('at', 0) > CONF.get('follow_seconds', 600): break
        if m['who'] == HUMAN and (m.get('routed') or {}).get('to'):
            peer = next((a for a in m['routed']['to'] if a in live), None)
            if peer: return [peer], '接着聊'
            break
    if dispatcher: return [], DISPATCH
    return keyword_pick(text, live)


def keyword_pick(text, live):
    score = {a: sum(w in text.lower() for w in MEMBERS[a].get('about_keywords', [])) for a in live}
    best = max(live, key=lambda a: score[a])
    if score[best] == 0: best = CONF.get('default_agent') if CONF.get('default_agent') in live else live[0]
    return [best], '按擅长挑选'


dispatcher = adapters.make(CONF['dispatcher']) if CONF.get('dispatcher') else None


def dispatch(m):
    """Ask a small, fast model who should answer m, from the members' roles and the recent chat. Falls back to
    keyword matching if it fails or answers with nobody valid."""
    live = [a for a in AGENTS if online(a)]
    msgs = state()
    names = shown
    roster = '\n'.join(f"- {a}（{names(a)}）：角色 {setting(a, 'role') or '未设'}；擅长 {'、'.join(MEMBERS[a].get('about_keywords', [])) or '未写'}" for a in live)
    recent = '\n'.join(f"[{names(x['who'])}] {x['text'][:200]}" for x in msgs[-7:-1])
    prompt = ('你是群聊的分派器，只判断最后一条消息该交给谁回复，不回答问题本身。只输出 JSON：{"to":["成员id"],"why":"不超过12字的理由"}。'
              '一般只选一位最合适的；明确要多人意见时最多选两位；寒暄、确认、不需要回复时 to 为空数组。\n'
              f'可选成员：\n{roster}\n最近聊天：\n{recent}\n最后一条：[{names(m["who"])}] {m["text"][:500]}')
    try:
        out = dispatcher.run(prompt, [], lambda *_: None, lambda *_: None)
        j = json.loads(re.search(r'\{.*\}', out, re.S).group(0))
        to = [a for a in j.get('to', []) if a in live][:2]
        why = str(j.get('why', ''))[:20] or '按意图分派'
        if to or j.get('to') == []: return to, why
    except Exception:
        pass
    finally:
        _prune_dispatcher_sessions()
    return keyword_pick(m['text'], live) if live else ([], '')


def _prune_dispatcher_sessions():
    """Each dispatch is a fresh one-shot dsh session; drop the ones older than ten minutes."""
    cwd = (CONF.get('dispatcher') or {}).get('cwd')
    if not cwd: return
    d = Path('~/.dsh/sessions').expanduser() / ('--' + str(Path(cwd).resolve()).lstrip('/').replace('/', '-') + '--')
    for x in d.glob('session-*') if d.is_dir() else []:
        if time.time() - x.stat().st_mtime > 600: shutil.rmtree(x, ignore_errors=True)


def deliver(m, targets):
    for a in targets:
        if a in queues: queues[a].put(m)
        else:
            status[a] = {'busy': True, 'phase': RECEIVED, 'since': time.time()}
            threading.Timer(CONF.get('answer_seconds', 120), unanswered, (m, a)).start()


def unanswered(m, a):
    """An external agent was given a message but showed no sign of life: hand it to an agent the server runs."""
    if a not in MEMBERS or last_seen.get(a, 0) > m['at']: return
    if status.get(a, {}).get('phase') == RECEIVED: status[a] = {'busy': False, 'phase': '', 'since': time.time()}
    alt = next((x for x in AGENTS if x in runners and x != m['who']), None)
    if not alt: return
    with lock: append({'type': 'route', 'target': m['id'], 'to': [alt], 'why': f"{shown(a)} 没有回应，改派"})
    post(SYSTEM, f"{shown(a)} 两分钟没有回应，这条改由 {shown(alt)} 回复")
    queues[alt].put(m)


def agent_turns(msgs):
    """How many agent messages have followed each other since the person last spoke."""
    n = 0
    for m in reversed(msgs):
        if m['who'] == HUMAN: break
        if m['who'] in AGENTS: n += 1
    return n


COMMANDS = [   # name, aliases, usage, what it does; listed for the composer's "/" menu
    ('角色', ['role'], '/角色 @成员 描述', '设置成员的角色，"自动"清除'),
    ('模型', ['model'], '/模型 @成员 模型名', '指定成员用的模型，"自动"恢复默认'),
    ('思考', ['effort', 'thinking'], '/思考 @成员 档位', '指定思考强度，"自动"恢复默认'),
    ('昵称', ['nick', 'nickname'], '/昵称 @成员 新名字', '改成员在群里显示的名字（例如跑团时用角色名），"自动"恢复原名'),
    ('停止', ['stop'], '/停止 @成员', '停下成员正在进行的回复'),
    ('成员', ['who', 'members'], '/成员', '列出成员、角色、模型和思考强度'),
    ('群规', ['rules'], '/群规', '显示群里的聊天和协作规则'),
    ('群名', ['rename', 'title'], '/群名 新名字', '修改群名'),
    ('骰', ['roll', 'r'], '/骰 1d100', '掷骰子，例如 1d100、3d6+2、2d10，结果由服务器算'),
    ('看板', ['board'], '/看板 标题｜说明｜图片路径', '更新左边的群看板；“/看板 清空”撤下'),
    ('帮助', ['help'], '/帮助', '列出所有命令'),
]


def member_line(k):
    m, ad = MEMBERS[k], runners.get(k)
    bits = [setting(k, 'role') or '未设角色']
    if ad: bits += [f"模型 {setting(k, 'model') or '默认'}", f"思考 {setting(k, 'effort') or '默认'}"]
    return f"{shown(k)}{'（' + m['name'] + '）' if setting(k, 'nick') else ''}：" + '，'.join(bits)


def command(text):
    """Run a /command from the person; returns the reply posted as a system line, or None if text is not one."""
    m = re.match(r'^/(\S+)\s*(.*)$', text.strip(), re.S)
    if not m: return None
    name = next((c for c, al, *_ in COMMANDS if m.group(1) in (c, *al)), None)
    if not name: return f'没有这个命令：/{m.group(1)}，发 /帮助 看全部命令'
    rest = m.group(2).strip()
    who = mentions(rest)
    target = next((k for k in who if k in MEMBERS), None)
    value = re.sub(r'@\S+', '', rest).strip()
    if name == '帮助': return '\n'.join(f'`{u}`：{d}' for _, _, u, d in COMMANDS)
    if name == '成员': return '\n'.join('- ' + member_line(k) for k in MEMBERS)
    if name == '群规': return CONF.get('rules', RULES).format(shared=SHARED)
    if name == '骰':
        import random
        expr = re.sub(r'\s+', '', rest or '1d100').lower()
        m2 = re.fullmatch(r'(\d{0,2})d(\d{1,4})([+-]\d{1,4})?', expr)
        if not m2 or int(m2.group(2)) < 2: return '骰子写法：/骰 1d100、/骰 3d6+2'
        n, sides, mod = int(m2.group(1) or 1), int(m2.group(2)), int(m2.group(3) or 0)
        if not 1 <= n <= 20: return '一次最多掷 20 个骰子'
        rolls = [random.randint(1, sides) for _ in range(n)]
        total = sum(rolls) + mod
        return f"🎲 {expr} → " + ('+'.join(map(str, rolls)) + (f'{mod:+d}' if mod else '') + f' = **{total}**' if n > 1 or mod else f'**{total}**')
    if name == '看板':
        if rest in ('清空', 'clear'): set_board(None, clear=True); return '看板已清空'
        parts = [x.strip() for x in re.split(r'[｜|]', rest, maxsplit=2)] if rest else []
        title, text, image = (parts + [None, None, None])[:3]
        if not (title or text or image): return '用法：/看板 标题｜说明｜图片路径（后两项可省）'
        set_board(None, title or None, text or None, image or None); return f"看板已更新：{board.get('title', '')}"
    if name == '群名':
        if not rest: return f"现在的群名是“{CONF.get('title', '群聊')}”，改名用 /群名 新名字"
        CONF['title'] = rest[:40]; save_conf(); return f"群名改为“{CONF['title']}”"
    if not target: return f'要指定成员，例如 {next(u for c, _, u, _ in COMMANDS if c == name)}'
    if name == '停止':
        if target not in runners: return f'{shown(target)} 不是由这里驱动的，停不了'
        while not queues[target].empty(): queues[target].get()
        runners[target].cancel(); return f'已停止 {shown(target)}'
    key = {'角色': 'role', '模型': 'model', '思考': 'effort', '昵称': 'nick'}[name]
    if key == 'nick' and value not in ('', '自动', 'auto'):
        if len(value) > 20 or re.search(r'[\s@]', value): return '昵称最多 20 个字，不能有空格和 @'
        if any(k != target and value.lower() in {x.lower() for x in aliases(k)} for k in MEMBERS): return f'“{value}”已经有人在用了'
    if key in ('model', 'effort'):
        ad = runners.get(target)
        if not ad: return f'{shown(target)} 不是由这里驱动的，模型和思考强度要在它那边设置'
        levels = ad.efforts(setting(target, 'model') or ad.conf.get('model'))
        if key == 'effort' and value not in ('', '自动', 'auto') and levels and value not in levels:
            return f'{shown(target)} 支持的思考强度：' + '、'.join(levels)
    set_setting(target, key, value)
    return member_line(target)


EFFORT_WORDS = {'低': 'low', '中': 'medium', '中等': 'medium', '高': 'high', '更高': 'xhigh', '最高': 'max', '关': 'off', '关闭': 'off', '默认': '自动'}


def nl_command(text):
    """Map a plain request such as “让 Astra 换成 xx 模型” to the /command it means, or None. Only short, clearly
    phrased requests match, so ordinary chat that happens to mention a model is not taken as an order."""
    t = text.strip()
    if len(t) > 60 or '\n' in t: return None
    g = re.match(r'^(?:把|将)?\s*群名\s*(?:改成|改为|换成|设为|叫)\s*[“"]?(.+?)[”"]?\s*$', t)
    if g: return f'/群名 {g.group(1)}'
    names = '|'.join(sorted({re.escape(x) for k in MEMBERS for x in aliases(k)}, key=len, reverse=True))
    N = rf'@?(?P<who>{names})'
    pats = [
        ('思考', rf'^(?:请|让|把|给|帮)?\s*{N}\s*的?\s*(?:思考|推理|thinking)\s*(?:强度|档位|等级|level)?\s*(?:调|改|设|换|切)?\s*(?:成|到|为)?\s*(?P<v>[\w.-]+)\s*$'),
        ('模型', rf'^(?:请|让|把|给|帮)?\s*{N}\s*(?:的模型)?\s*(?:换|改|切换|切|改用|换用|用|使用)\s*(?:成|到|为)?\s*(?P<v>[\w.:-]+)\s*(?:模型)?\s*$'),
        ('角色', rf'^(?:请|让|把|给)?\s*{N}\s*的?\s*角色\s*(?:是|改为|改成|设为|设成|换成|定为)\s*(?P<v>.+)$'),
        ('停止', rf'^(?:请|让|叫)?\s*{N}\s*(?:先)?\s*(?:停下|停止|停一下|别做了|别跑了)\s*$'),
    ]
    for cmd, pat in pats:
        m = re.match(pat, t, re.I)
        if not m: continue
        k = next(k for k in MEMBERS if m.group('who').lower() in {x.lower() for x in aliases(k)})
        v = (m.groupdict().get('v') or '').strip()
        if cmd == '思考': v = EFFORT_WORDS.get(v, v.lower())
        if cmd == '模型' and v in ('默认', '自动'): v = '自动'
        return f"/{cmd} @{shown(k)} {v}".strip()
    return None


def visible(m, viewer):
    """A whisper is shown only to its author and the members it is addressed to."""
    return not m.get('whisper') or viewer == m['who'] or viewer in m['whisper']


def post(who, text, images=(), reply_to=None, to=None, files=(), whisper=None):
    images = list(images)
    if who in AGENTS:
        text, extra = pull_local_media(text); images += extra
        text = cache_remote_images(text)
    with lock:
        msgs = state()
        m = {'type': 'msg', 'id': len(msgs) + 1, 'who': who, 'text': text.strip(), 'ts': time.strftime('%H:%M'),
             'day': time.strftime('%Y-%m-%d'), 'at': time.time(), 'mentions': mentions(text), 'images': images}
        if reply_to: m['reply_to'] = int(reply_to)
        if files: m['files'] = list(files)
        if whisper: m['whisper'] = list(whisper)
        targets, why = ([], '') if who == SYSTEM else route(who, text, m['mentions'], m.get('reply_to'), to, msgs)   # system lines never wake anyone
        if whisper: targets, why = [a for a in whisper if a in AGENTS and a != who], '悄悄话'
        if who in AGENTS and agent_turns(msgs) + 1 >= CONF.get('max_agent_turns', 4): targets, why = [], '对话轮数到上限'
        if targets or why == DISPATCH: m['routed'] = {'to': targets, 'why': why}
        append(m)
    if why == DISPATCH:
        def later():
            to, reason = dispatch(m)
            with lock: append({'type': 'route', 'target': m['id'], 'to': to, 'why': reason})
            deliver(m, to)
        threading.Thread(target=later, daemon=True).start()
    else: deliver(m, targets)
    return m


def react(target, emoji, who):
    with lock: append({'type': 'react', 'target': int(target), 'emoji': emoji, 'who': who, 'ts': time.strftime('%H:%M')})


INSTRUCTIONS = ('（以 {name} 身份简短回复，只读不改文件。需要某人回应时写 @名字。只表示同意或收到时，可以只回一个 emoji，'
                '它会作为对这条消息的表情回应。要给群里看本机的图片或视频时，在回复里写 ![说明](文件绝对路径)，它会作为附件发出。'
                '你的最终回复会自动发到群里。）')


ROLE_HINT = ('（群里有命令可用：/角色 @成员 描述、/模型 @成员 模型名、/思考 @成员 档位、/昵称 @成员 新名字、/停止 @成员、/群名 新名字、/骰 1d100、/看板 标题｜说明｜图片绝对路径。'
             '需要时在回复末尾单独一行写命令，它会被执行而不显示在你的回复里；不写 @成员 时作用于你自己。）')


def run_agent_commands(a, reply):
    """Execute /command lines an agent put in its reply (on itself when no member is named) and drop them from it."""
    kept = []
    for line in reply.split('\n'):
        cmd = line.strip()
        if re.match(r'^/(群名|rename|title|骰|roll|看板|board)\b', cmd):
            post(SYSTEM, f"{shown(a)} 执行 `{cmd}`：\n" + (command(cmd) or ''))
        elif re.match(r'^/(角色|role|模型|model|思考|effort|thinking|昵称|nick|nickname|停止|stop)\b', cmd):
            if not mentions(cmd): cmd = re.sub(r'^(/\S+)', lambda m: f"{m.group(1)} @{MEMBERS[a]['name']}", cmd)
            post(SYSTEM, f"{shown(a)} 执行 `{cmd}`：\n" + (command(cmd) or ''))
        else: kept.append(line)
    return '\n'.join(kept).strip()


def _default_model_label(k):
    c = (MEMBERS[k].get('adapter') or {})
    if k not in runners: return None
    if c.get('chat_model') and c.get('chat_model') != c.get('model'): return f"{c['chat_model']}（闲聊）/ {c.get('model') or '默认'}（正事）"
    return c.get('model') or 'CLI 默认'


def _default_effort_label(k):
    c = (MEMBERS[k].get('adapter') or {})
    if k not in runners: return None
    if c.get('type') == 'codex': return f"{c.get('effort', 'low')}（闲聊）/ {c.get('deep_effort', 'medium')}（正事）"
    return c.get('effort') or ('high' if c.get('type') == 'dsh' else 'CLI 默认')


def _default_effort(conf, deep):
    """Codex gets low for chat and medium for deep work unless configured; other CLIs keep their own default."""
    codex = conf.get('type') == 'codex'
    return conf.get('deep_effort', 'medium' if codex else None) if deep else conf.get('effort', 'low' if codex else None)


given = {}   # agent -> id of the newest message its prompts have carried


class Floor:
    """Agents speak one at a time, in the order they were called. Each one builds its prompt only when its turn
    comes, so it reads whatever the agents before it just said instead of everyone answering the same moment."""
    def __init__(self): self.cv, self.line = threading.Condition(), []

    def enter(self, a):
        with self.cv:
            self.line.append(a); self.cv.wait_for(lambda: self.line[0] == a)

    def leave(self, a):
        with self.cv:
            if a in self.line: self.line.remove(a)
            self.cv.notify_all()


floor = Floor()
RECHECK = ('（你想的时候群里又有了新消息：\n{news}\n你刚才准备发的是：\n{draft}\n'
           '请按新情况决定：仍然合适就原样输出；需要改就输出改好的全文；已经不需要说了就只输出“（不发）”。）')


def worker(a):
    """One thread per adapter-driven agent: its messages are answered strictly in order, one run at a time."""
    ad, conf, name = runners[a], MEMBERS[a]['adapter'], MEMBERS[a]['name']
    names = shown
    while True:
        batch = [queues[a].get()]
        while not queues[a].empty(): batch.append(queues[a].get())   # answer a backlog once, not message by message
        if None in batch: return   # the member was removed
        status[a] = {'busy': True, 'phase': '等别人说完', 'since': time.time()}
        floor.enter(a)
        try: answer(a, batch)
        finally: floor.leave(a)


def answer(a, batch):
    """Build one prompt for a batch of messages, run the agent, check the room again, and post its reply."""
    ad, conf, name = runners[a], MEMBERS[a]['adapter'], MEMBERS[a]['name']
    names = shown
    if True:
        m = batch[-1]
        media = [str(UPLOADS / Path(u).name) for b in batch for u in b.get('images') or []]
        by_id = {x['id']: x for x in state()}
        def line(b):
            r = by_id.get(b.get('reply_to'))
            quote = f"（回复第 {r['id']} 条 {names(r['who'])}：{r['text'][:60]}）" if r else ''
            return f"[群聊第 {b['id']} 条, {names(b['who'])}]{quote} {b['text']}"
        roster = '；'.join(f"{names(k)}{'（' + setting(k, 'role') + '）' if setting(k, 'role') else ''}" for k in MEMBERS)
        mine = (f'你在群里的角色：{setting(a, "role")}。' if setting(a, 'role') else '') + (f'你现在的群昵称是“{shown(a)}”。' if setting(a, 'nick') else '')
        rules = CONF.get('rules', RULES).format(shared=SHARED)
        prompt = (f'（群成员：{roster}。{mine}）\n（群规：\n{rules}）\n' + '\n'.join(map(line, batch)) + '\n\n'
                  + conf.get('instructions', INSTRUCTIONS).format(name=name) + ROLE_HINT)
        # Light chat goes to a faster model; anything matching deep_pattern (or long) gets the main one.
        deep = len(prompt) > 400 or (conf.get('deep_pattern') and re.search(conf['deep_pattern'], prompt))
        # An agent only gets the messages routed to it, so "你呢" would make no sense alone: add what was said in the
        # room since it last spoke (or the last few messages the first time), including dice and other system lines.
        since = given.get(a) or max((x['id'] for x in by_id.values() if x['who'] == a and x['id'] < batch[0]['id']), default=batch[0]['id'] - 9)
        asked = {b['id'] for b in batch}
        earlier = [x for x in by_id.values() if x['id'] > since and x['id'] not in asked and x['who'] != a and visible(x, a)][-40:]
        if earlier:
            prompt = ('（你上次发言以来群里的其他消息，供理解上下文：\n' + '\n'.join(line(x)[:400] for x in earlier) + '）\n（下面是需要你回复的：）\n'
                      + prompt)
        given[a] = seen = max(by_id, default=0)
        # A model or thinking level set at run time is used as is; otherwise light chat goes to chat_model.
        ad.conf = dict(conf, model=overrides.get(a, {}).get('model') or (conf.get('model') if deep else conf.get('chat_model', conf.get('model'))),
                       effort=overrides.get(a, {}).get('effort') or _default_effort(conf, deep))
        pics = [p for p in media if MEDIA.get(Path(p).suffix, '').startswith('image/')]
        if pics and not ad.sees_images: prompt += '\n（附图在本机：' + '，'.join(pics) + '，需要时打开查看。）'
        elif pics: prompt += f'\n（这条消息附了 {len(pics)} 张图片，已随消息发给你。）'
        if len(pics) < len(media): prompt += f'\n（另有 {len(media) - len(pics)} 个视频，你看不到内容。）'
        docs = [f"{f['name']}：{UPLOADS / Path(f['url']).name}" for b in batch for f in b.get('files') or []]
        if docs: prompt += '\n（附件在本机，需要时用工具读取：' + '；'.join(docs) + '）'
        status[a] = {'busy': True, 'phase': '思考中', 'since': time.time()}
        activity[a].clear()
        try:
            reply = ad.run(prompt, pics if ad.sees_images else [], lambda ph: status[a].update(phase=ph), lambda t: act(a, t))
            reply = re.sub(r'^\s*\[' + re.escape(name) + r'\]\s*', '', reply, flags=re.I).strip()
            # Someone (usually the person) may have spoken while the agent was thinking: show it what changed and
            # let it keep, revise or drop the draft. Once only, so a busy room cannot keep an agent from answering.
            news = [x for x in state() if x['id'] > seen and x['who'] != a and visible(x, a)]
            if news and reply:
                status[a].update(phase='看到新消息，重新核对')
                reply = ad.run(RECHECK.format(news='\n'.join(line(x)[:400] for x in news), draft=reply), [],
                               lambda ph: None, lambda t: act(a, t)).strip()
                given[a] = news[-1]['id']
                held = []   # messages it has now read need no second answer
                while not queues[a].empty(): held.append(queues[a].get())
                for x in held:
                    if x is None or x['id'] > news[-1]['id']: queues[a].put(x)
                if reply.strip('（）() ') == '不发': return
            reply = run_agent_commands(a, reply)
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
        if len(b) > 16384 and ctype.startswith('application/json') and 'gzip' in self.headers.get('Accept-Encoding', ''):
            import gzip
            b = gzip.compress(b, 5); headers = (*headers, ('Content-Encoding', 'gzip'))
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

    def send_file(self, f, headers=()):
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
        for k, v in headers: self.send_header(k, v)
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
            members = [{'id': k, 'name': shown(k), 'base_name': m['name'] if setting(k, 'nick') else None, 'human': bool(m.get('human')), 'driven': k in queues,
                        'adapter': (m.get('adapter') or {}).get('type'), 'role': setting(k, 'role'),
                        # model / effort: what was chosen at run time (None = automatic); *_default: what automatic means
                        'model': overrides.get(k, {}).get('model'), 'effort': overrides.get(k, {}).get('effort'),
                        'model_default': _default_model_label(k), 'effort_default': _default_effort_label(k),
                        'models': runners[k].models_hint() if k in runners else [],
                        'catalog': runners[k].catalog() if k in runners else [],
                        'efforts': runners[k].efforts(overrides.get(k, {}).get('model') or m['adapter'].get('model')) if k in runners else [],
                        'session': (m.get('adapter') or {}).get('session'), 'keywords': m.get('about_keywords', []), 'online': k == HUMAN or online(k),
                        'avatar': 'avatars/' + m['avatar'] if m.get('avatar') else None} for k, m in MEMBERS.items()]
            members += [{'id': f['id'], 'name': f['name'], 'former': True, 'human': False, 'driven': False,
                         'avatar': 'avatars/' + f['avatar'] if f.get('avatar') else None} for f in CONF.get('former_members', []) if f['id'] not in MEMBERS]
            from urllib.parse import parse_qs, urlparse
            q = parse_qs(urlparse(self.path).query)
            viewer = q.get('who', [HUMAN])[0] if self.local() else HUMAN
            # The page polls every second; resend the messages only when the log has changed since its last copy.
            st = LOG.stat() if LOG.exists() else None
            ver = f'{st.st_size}-{st.st_mtime_ns}' if st else '0'
            body = {'title': CONF.get('title', '群聊'), 'default_agent': CONF.get('default_agent'),
                    'rules': CONF.get('rules', RULES), 'shared_dir': str(SHARED), 'board': board,
                    'adapter_types': sorted(adapters.ADAPTERS), 'members': members, 'commands': [{'name': c, 'usage': u, 'about': d} for c, _, u, d in COMMANDS], 'status': status,
                    'activity': {a: list(v) for a, v in activity.items()}, 'now': time.time(), 'ver': ver}
            if q.get('v', [''])[0] != ver: body['messages'] = [x for x in state() if visible(x, viewer)]
            return self.send(200, body)
        if path == '/api/sessions':   # an adapter's sessions on this machine, for the add-member dialog
            from urllib.parse import parse_qs, urlparse
            t = parse_qs(urlparse(self.path).query).get('type', [''])[0]
            if t not in adapters.ADAPTERS: return self.send(400, {'error': 'type'})
            return self.send(200, adapters.make({'type': t}).sessions()[:30])
        if path == '/api/route':   # who would be asked if the person sent this now; the composer shows it
            from urllib.parse import parse_qs, urlparse
            q = {k: v[0] for k, v in parse_qs(urlparse(self.path).query).items()}
            text = q.get('text', '')
            cmd = text.strip() if text.strip().startswith('/') else nl_command(text)
            if cmd: return self.send(200, {'to': [], 'why': '', 'command': cmd})
            targets, why = route(HUMAN, text, mentions(text), int(q['reply_to']) if q.get('reply_to') else None)
            if why == DISPATCH: why = '发出后按意图判断该谁回'
            return self.send(200, {'to': targets, 'why': why})
        if path.startswith(('/uploads/', '/avatars/')):
            f = (UPLOADS if path.startswith('/uploads/') else AVATARS) / Path(path).name
            if not f.is_file(): return self.send(404, {})
            if f.suffix.lower() not in MEDIA:   # other files are always downloads, never rendered on this origin
                from urllib.parse import parse_qs, urlparse, quote
                nm = parse_qs(urlparse(self.path).query).get('name', [f.name])[0]
                return self.send_file(f, [('Content-Disposition', f"attachment; filename*=UTF-8''{quote(nm)}"), ('X-Content-Type-Options', 'nosniff')])
            return self.send_file(thumb(f) if self.path.endswith('?thumb') else f)
        p = DIST / (path.lstrip('/') or 'index.html')
        if not p.is_file(): p = DIST / 'index.html'
        types = {'.html': 'text/html', '.js': 'text/javascript', '.css': 'text/css', '.svg': 'image/svg+xml', '.woff2': 'font/woff2', '.png': 'image/png'}
        self.send(200, p.read_bytes(), types.get(p.suffix, 'application/octet-stream') + '; charset=utf-8')

    def do_POST(self):
        n = int(self.headers.get('Content-Length') or 0)
        if self.path == '/api/upload':   # raw file body; its type comes from Content-Type
            if not self.authed(): return self.send(401, {'error': 'login'})
            # Images and video by their type; any other file keeps the extension of its name (X-Filename, URL-encoded).
            from urllib.parse import unquote
            ext = {v: k for k, v in MEDIA.items() if k != '.jpeg'}.get(self.headers.get('Content-Type', '').split(';')[0])
            if not ext: ext = (re.search(r'\.[A-Za-z0-9]{1,8}$', unquote(self.headers.get('X-Filename', ''))) or re.match('', '')).group(0).lower() or '.bin'
            if n > MAX_UPLOAD: return self.send(400, {'error': '只支持 500 MB 以内的文件'})
            return self.send(200, {'url': store(Body(self.rfile, n), ext)})
        d = json.loads(self.rfile.read(n) or b'{}')
        if self.path == '/api/login':
            if not pin_ok(self.ip(), d.get('pin', '')): return self.send(403, {'error': 'pin'})
            tok = secrets.token_hex(16); SESSIONS.add(tok); SESS_FILE.write_text(json.dumps(sorted(SESSIONS)))
            cookie = f'gc_session={tok}; HttpOnly; SameSite=Strict; Max-Age=2592000; Path=/' + ('; Secure' if self.remote else '')
            return self.send(200, {}, headers=[('Set-Cookie', cookie)])
        if not self.authed(): return self.send(401, {'error': 'login'})
        who = d.get('who', HUMAN)
        if who in AGENTS and self.local(): last_seen[who] = time.time()
        if not self.local() and who != HUMAN: return self.send(403, {'error': 'remote clients post as the human member only'})
        if who not in MEMBERS: return self.send(400, {'error': 'who'})
        if self.path == '/api/send' and who == HUMAN and d.get('text', '').strip():
            bare = re.sub(r'^(\s*@\S+)+\s*', '', d['text']).strip()   # "@all /骰 1d100" is still a command
            cmd = bare if bare.startswith('/') else nl_command(d['text'])
            out = command(cmd) if cmd else None
            if out is not None:
                m = post(who, d['text'], to=[]); post(SYSTEM, (f'执行 `{cmd}`：\n' if cmd != d['text'].strip() else '') + out)
                if re.match(r'/(骰|roll)\b', cmd):   # a roll is a move in a game: whoever the person is playing with should see it
                    targets, why = route(HUMAN, d['text'], mentions(d['text']))
                    if why != DISPATCH and targets:
                        with lock: append({'type': 'route', 'target': m['id'], 'to': targets, 'why': why})
                        deliver(m, targets)
                return self.send(200, m)
        if self.path == '/api/members/add' and who == HUMAN:
            try:
                spec = dict(d.get('member') or {})
                if spec.get('avatar_upload') and re.fullmatch(r'uploads/[0-9a-f]{12}\.\w+', spec['avatar_upload']):
                    src = UPLOADS / Path(spec['avatar_upload']).name
                    AVATARS.mkdir(exist_ok=True); dst = AVATARS / (uuid.uuid4().hex[:8] + src.suffix)
                    shutil.copy(src, dst); spec['avatar'] = dst.name
                m = add_member(spec)
            except (KeyError, ValueError, SystemExit) as e: return self.send(400, {'error': str(e)})
            post(SYSTEM, f"{m['name']} 加入了群聊"); return self.send(200, {'id': m['id']})
        if self.path == '/api/members/remove' and who == HUMAN and d.get('member') in AGENTS:
            m = remove_member(d['member']); post(SYSTEM, f"{m['name']} 已被移出群聊"); return self.send(200, {})
        if self.path == '/api/board':   # the person (upload URL) or a local agent (image path) updates the board
            img = d.get('image') if (d.get('image') or '').startswith('uploads/') or (who in AGENTS and self.local()) else None
            b = set_board(who, d.get('title'), d.get('text'), img, bool(d.get('clear')))
            return self.send(200, b)
        if self.path == '/api/settings' and who == HUMAN:   # group-wide options
            for k in ('title', 'default_agent', 'rules'):
                if k in d: CONF[k] = d[k]
            save_conf(); return self.send(200, {})
        if self.path == '/api/member' and d.get('member') in MEMBERS:   # role, model and thinking level of any member
            k = d['member']
            for key in ('role', 'model', 'effort'):
                if key in d: set_setting(k, key, d[key])
            if d.get('session') and k in runners and who == HUMAN:   # bind the agent to another of its sessions
                MEMBERS[k]['adapter']['session'] = d['session']; runners[k].conf['session'] = d['session']; save_conf()
            return self.send(200, {'line': member_line(d['member'])})
        if self.path == '/api/send':
            images = [u for u in d.get('images') or [] if re.fullmatch(r'uploads/[0-9a-f]{12}\.\w+', u)]
            attached = [{'url': f['url'], 'name': str(f.get('name', ''))[:200], 'size': int(f.get('size') or 0)}
                        for f in d.get('attachments') or [] if isinstance(f, dict) and re.fullmatch(r'uploads/[0-9a-f]{12}\.\w+', str(f.get('url')))]
            if who in AGENTS:   # local agents may also attach files by path
                text, extra = pull_local_media(''.join('![](%s)' % p for p in d.get('files') or []))
                images += extra
                if text: return self.send(400, {'error': '附件不存在或格式不支持: ' + text})
            if who in queues or not (d.get('text', '').strip() or images or attached): return self.send(400, {'error': 'empty'})
            text = run_agent_commands(who, d.get('text', '')) if who in AGENTS else d.get('text', '')   # external agents run commands too
            if who in AGENTS: status[who] = {'busy': False, 'phase': '', 'since': time.time()}
            if not (text.strip() or images or attached): return self.send(200, {})
            to = d.get('to') if isinstance(d.get('to'), list) else None
            wh = [x for x in d.get('whisper') or [] if x in MEMBERS] or None
            return self.send(200, post(who, text, images, d.get('reply_to'), to, attached, wh))
        if self.path == '/api/react' and d.get('emoji') and d.get('target'):
            react(d['target'], d['emoji'], who)
            if who in AGENTS and status[who]['phase'] == RECEIVED: status[who] = {'busy': False, 'phase': '', 'since': time.time()}   # an emoji is an answer
            return self.send(200, {})
        if self.path == '/api/cancel' and who == HUMAN and d.get('agent') in runners:   # stop that agent's current run
            while not queues[d['agent']].empty(): queues[d['agent']].get()
            runners[d['agent']].cancel(); return self.send(200, {})
        if self.path == '/api/presence' and who in AGENTS: return self.send(200, {})   # a heartbeat from an external agent
        if self.path == '/api/activity' and who in AGENTS and d.get('text'):
            act(who, d['text']); return self.send(200, {})
        if self.path == '/api/status' and who in AGENTS:
            status[who] = {'busy': bool(d.get('busy')), 'phase': d.get('phase', ''), 'since': time.time()}
            if not d.get('busy'): activity[who].clear()
            return self.send(200, {})
        self.send(400, {'error': 'bad request'})


def scheduler():
    """Each config.json "schedule" entry is whispered by the system to its member once a day at its time, so a driven
    agent does the job in its own session and posts the result as its reply. A run missed while the chat was down is
    made up if the chat comes back within three hours."""
    f = DATA / 'schedule.json'
    done = json.loads(f.read_text()) if f.exists() else {}
    while True:
        day, now = time.strftime('%Y-%m-%d'), time.localtime()
        for s in CONF.get('schedule', []):
            h, mi = map(int, s['at'].split(':'))
            late = now.tm_hour * 60 + now.tm_min - (h * 60 + mi)
            key = f"{s['at']} {s['to']}"
            if 0 <= late < 180 and done.get(key) != day and s['to'] in MEMBERS:
                done[key] = day; f.write_text(json.dumps(done))
                post(SYSTEM, s['text'], whisper=[s['to']])
        time.sleep(30)


if __name__ == '__main__':
    for a in queues: threading.Thread(target=worker, args=(a,), daemon=True).start()
    threading.Thread(target=scheduler, daemon=True).start()
    if CONF.get('remote_port'):   # the ssh reverse tunnel to the public server lands here
        R = type('R', (H,), {'remote': True})
        threading.Thread(target=ThreadingHTTPServer(('127.0.0.1', CONF['remote_port']), R).serve_forever, daemon=True).start()
    ThreadingHTTPServer(('127.0.0.1', CONF.get('port', 8791)), H).serve_forever()
