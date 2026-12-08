"""一个人和几个本地智能体之间的群聊。

成员、头像和智能体设置放在 config.json 里（见 config.example.json）；聊天记录、上传文件和头像放在 data/ 里。
两者都不属于仓库。需要时可用 CHAT_CONFIG 和 CHAT_DATA 指向别处。

带 “adapter” 一节的智能体由服务器通过 adapters.py 驱动（Codex、Claude Code 或任何 CLI）：
只发出它的最终回复，进度显示为一行状态。没有这一节的智能体是“外接”的，
通过 HTTP API 或 mcp_chat.py 自己参与。工具调用和推理从不进入聊天记录。

谁来回答（route()）：每个人都能看到每条消息，但只有消息被路由到的智能体才开始干活。消息发给它 @ 到的成员
或它回复的那条消息的作者；否则发给这个人刚才在交谈的智能体；否则按 “about” 关键词挑一个智能体
（“大家怎么看”会问两个）。“好”这类应答不发给任何人，智能体之间只在被 @ 时互相回答，
智能体之间的来回对话到 max_agent_turns 就停。

运行：python3 server.py   然后打开 http://127.0.0.1:8791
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
for m in MEMBERS.values():   # 旧配置把 Codex 设置叫作 "codex"
    if m.get('codex') and not m.get('adapter'): m['adapter'] = dict(m.pop('codex'), type='codex')
HUMAN = next(k for k, m in MEMBERS.items() if m.get('human'))
AGENTS = [k for k, m in MEMBERS.items() if not m.get('human')]   # 增删成员时会变
SYSTEM = 'system'
RECEIVED = '已收到消息'   # 外接智能体从收到路由给它的消息到作答之间的状态
MEDIA = {'.png': 'image/png', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.webp': 'image/webp', '.gif': 'image/gif',
         '.mp4': 'video/mp4', '.webm': 'video/webm', '.mov': 'video/quicktime'}
MAX_UPLOAD = 500 << 20
THUMBS = UPLOADS / 'thumbs'; THUMBS.mkdir(exist_ok=True)
# 远程访问（通往公网服务器的 ssh 隧道）需要 config.json 里的 PIN；127.0.0.1 上的本地智能体不需要。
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
# 每个智能体此刻在做什么（读的文件、跑的命令）。在页面上实时显示，从不写进聊天记录。
activity = {a: deque(maxlen=8) for a in AGENTS}
queues = {a: queue.Queue() for a in AGENTS if MEMBERS[a].get('adapter')}
runners = {a: adapters.make(MEMBERS[a]['adapter']) for a in queues}
EMOJI_ONLY = re.compile(r'^[\U0001F300-\U0001FAFF☀-➿️‍]{1,8}$')
LOCAL_MEDIA = re.compile(r'!\[[^\]]*\]\(((?:/|~/)[^)\s]+)\)')
# 运行时改过的角色、模型和思考档位（由人改，或由智能体改自己的角色）与 config.json 分开保存在
# data/members.json 里，并优先于配置里的值。
SHARED = DATA / 'shared'; SHARED.mkdir(exist_ok=True)   # 所有成员都能写的唯一目录，用来交接文件
# 每个智能体每条消息都会收到的群规；可在设置对话框里修改（config.json 里的 "rules"）。
RULES = """1. 只在被叫到时回复；先给结论，简短，不确定就说不确定，不编造事实和数据。
2. 按各自角色分工；别人正在做的事不要重复做；需要别人帮忙时 @ 对方，并说清要什么、给什么材料。
3. 文件：各自在自己的工作目录里工作；共享目录 {shared} 用来交换文件，产出放在这里，并在群里给出完整路径；不改、不删别人工作目录里的文件；附图或视频用 ![说明](绝对路径)。
4. 不泄露密钥、口令和私人信息；不对外发消息、不推送代码、不花钱，除非用户在群里明确要求。
5. 改别人的角色、模型、思考强度前，在群里说明理由；用户的决定优先。"""
BOARD_FILE = DATA / 'board.json'   # 群里的看板：一张图、一个标题和一段说明，显示在聊天旁边
board = json.loads(BOARD_FILE.read_text()) if BOARD_FILE.exists() else {}


def set_board(who, title=None, text=None, image=None, clear=False):
    """替换看板上给出的字段；智能体传本地图片路径，人传上传后的 URL。"""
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
    """成员 a 当前的角色 / 模型 / 思考档位：运行时改过的值，否则取配置。"""
    o = overrides.get(a, {})
    if key in o: return o[key]
    return MEMBERS[a].get('role') if key == 'role' else (MEMBERS[a].get('adapter') or {}).get(key)


def shown(k):
    """成员在群里显示的名字：用 /昵称 设的昵称，否则是配置里的名字。"""
    return (setting(k, 'nick') or MEMBERS[k]['name']) if k in MEMBERS else k


def aliases(k):
    """在 @ 或命令里指代成员 k 的所有名字：id、配置里的名字和昵称。"""
    return {k, MEMBERS[k]['name'], setting(k, 'nick')} - {None}


def save_conf():
    CONF['members'] = list(MEMBERS.values())
    CONF_PATH.write_text(json.dumps(CONF, ensure_ascii=False, indent=1))


def add_member(spec):
    """在群聊运行时添加智能体；它会保存到 config.json，并立刻开始回答。"""
    mid = re.sub(r'\W+', '-', spec.get('id') or spec['name']).strip('-').lower() or uuid.uuid4().hex[:6]
    if mid in MEMBERS: raise ValueError(f'已有成员 {mid}')
    m = {'id': mid, 'name': spec['name'].strip()}
    for k in ('avatar', 'role', 'about_keywords'):
        if spec.get(k): m[k] = spec[k]
    if spec.get('adapter', {}).get('type'): m['adapter'] = spec['adapter']
    if m.get('adapter'):
        ad = m['adapter'] = dict(m['adapter'])
        perm = ad.pop('permission', None)
        if perm: set_permission(ad, perm)
        same = next((k for k, x in MEMBERS.items() if ad.get('session') and (x.get('adapter') or {}).get('session') == ad['session']), None)
        if same: raise ValueError(f'这个会话已经是 {shown(same)} 在用，两个成员共用一个会话会互相打断')
        if ad.get('session') and not ad.get('cwd'):   # CLI 只能在会话当初的工作目录里找到它
            ad['cwd'] = next((x['project'] for x in adapters.make(ad).sessions()
                              if x['id'] == ad['session'] and str(x.get('project')).startswith(('/', '~'))), None)
        if not ad.get('cwd'):   # 新会话有自己的工作目录
            ad['cwd'] = str(DATA / 'workspaces' / mid); Path(ad['cwd']).mkdir(parents=True, exist_ok=True)
        adapters.make(ad)   # 类型未知时尽早报错
    with lock:
        MEMBERS[mid] = m; AGENTS.append(mid)
        status[mid] = {'busy': False, 'phase': '', 'since': 0}; activity[mid] = deque(maxlen=8)
        if m.get('adapter'):
            queues[mid] = queue.Queue(); runners[mid] = adapters.make(m['adapter'])
            threading.Thread(target=worker, args=(mid,), daemon=True).start()
        save_conf()
    return m


def set_permission(conf, value):
    """把页面上选的权限写进适配器配置里这个 CLI 自己的键（Claude Code 的 permission_mode、Codex 的 sandbox……）。"""
    key, _, options = adapters.make(conf).PERMISSION or (None, None, [])
    if value not in [v for v, _ in options]: raise ValueError(f'{conf.get("type")} 没有这个权限：{value}')
    conf[key] = value


def allowed(conf):
    """告诉智能体它在这里能做什么，和页面上选的权限一致。"""
    p = adapters.ADAPTERS[conf['type']].PERMISSION
    if not p or 'instructions' in conf: return ''   # 自己写了说明的成员以说明为准
    label = dict(p[2]).get(permission(conf), permission(conf))
    return f'\n（你在这里的权限：{label}。' + ('只读文件，不要改动。）' if permission(conf) in ('plan', 'read-only') else '需要时可以改工作目录里的文件。）')

def permission(conf):
    p = adapters.ADAPTERS[conf['type']].PERMISSION
    return conf.get(p[0]) or p[1] if p else None


def remove_member(mid):
    """移除智能体；它以前的消息保留它的名字和头像（存在 former_members 下）。"""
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
        elif e['type'] == 'route' and e['target'] in by_id:   # 消息派给了谁，在消息发出后才决定
            by_id[e['target']]['routed'] = {'to': e['to'], 'why': e['why']}
        elif e['type'] == 'react' and e['target'] in by_id:
            r = by_id[e['target']]['reactions']
            if e['who'] in AGENTS:   # 智能体在每条消息上至多保留一个表情；新的替换旧的
                for k in [k for k, v in r.items() if e['who'] in v and k != e['emoji']]:
                    r[k].remove(e['who'])
            who = r.setdefault(e['emoji'], [])
            who.remove(e['who']) if e['who'] in who else who.append(e['who'])
            for k in [k for k, v in r.items() if not v]: del r[k]
    return msgs


def append(e):
    with LOG.open('a') as f: f.write(json.dumps(e, ensure_ascii=False) + '\n')


def plain(text):
    """去掉行内代码和代码块后的文字：代码里的 @名字 是示例，不是在叫人。"""
    return re.sub(r'```.*?```|`[^`]*`', ' ', text, flags=re.S)


def mentions(text):
    text = plain(text)
    return sorted({k for k, m in MEMBERS.items()
                   if any(re.search('@' + re.escape(x) + r'(?![A-Za-z0-9_])', text, re.I) for x in aliases(k))})


def store(src, ext):
    """把上传的或本地的媒体文件复制进 data/uploads，返回它的 URL。"""
    name = uuid.uuid4().hex[:12] + ext
    with (UPLOADS / name).open('wb') as f: shutil.copyfileobj(src, f)
    return 'uploads/' + name


def thumb(f):
    """上传图片的 1280 像素 JPEG，第一次请求时生成；聊天列表加载它而不是原图。
    没有 Pillow，或者是 GIF 和视频时，用原文件。"""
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
    """把智能体写的 ![说明](/local/file.png) 变成附件，让智能体能展示本地图片和视频。"""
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
    """保存智能体链接的远程图片，让消息指向我们的副本：中国大陆的手机常常连不上原站，链接也会失效。
    下载失败的链接保持原样。"""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    def sub(m):
        try:
            # 有防盗链的网站会拒绝不带 Referer 的请求；带上它自己的源站地址就能通过。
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


# 外接智能体 -> 它最后一次请求的时间；服务器驱动的智能体总是在线。重启也算一次存活信号，
# 这样重启后不会把所有外接智能体都标成离线，直到它们下一次心跳。
last_seen = {a: time.time() for a in AGENTS}


def online(a):
    return a in runners or time.time() - last_seen.get(a, 0) < CONF.get('presence_seconds', 600)


DISPATCH = '判断中'   # route() 的这个结果表示：消息发出后交给分派模型决定


def route(who, text, mentioned, reply_to=None, to=None, msgs=None):
    """哪些智能体应该为这条消息开始干活，以及原因（发送前显示给发送者）。"""
    msgs = state() if msgs is None else msgs
    by_id = {m['id']: m for m in msgs}
    if to is not None: return [a for a in to if a in AGENTS and a != who], '指定'
    if who == HUMAN and re.search(r'@(all|所有人|全体|大家)(?![A-Za-z0-9_])', plain(text), re.I):   # 只有人能叫醒所有人
        return [a for a in AGENTS if a != who and online(a)], '@所有人'
    if mentioned: return [a for a in mentioned if a in AGENTS and a != who], '点名'
    # 消息以某人的名字开头（“claude 你怎么…”），和 @ 一样是在叫他。
    lead = next((a for a in AGENTS if a != who and re.match(r'\s*(' + '|'.join(map(re.escape, aliases(a))) + r')(?![A-Za-z0-9_])', text, re.I)), None)
    if lead: return [lead], '点名'
    if reply_to in by_id and by_id[reply_to]['who'] in AGENTS and by_id[reply_to]['who'] != who:
        return [by_id[reply_to]['who']], '回复'
    if who != HUMAN:   # 智能体之间只在被叫到时互相回答，回答发回给提问的那个智能体
        asked = next((m for m in reversed(msgs[-20:]) if who in (m.get('routed') or {}).get('to', [])), None)
        if asked and asked['who'] in AGENTS and asked['who'] != who: return [asked['who']], '回复'
        return [], ''
    if ACK.match(text.strip()): return [], '不需要回复'
    live = [a for a in AGENTS if online(a)]   # 不在听的智能体会让消息没人回答
    if not live: return [], '没有在线的成员'
    if EVERYONE.search(text): return live[:CONF.get('everyone_limit', 2)], '问大家'
    # 人上一条消息发给的智能体会在一段时间内保有发言权；中间只是发了条消息的智能体（一份报告、一份每日摘要）
    # 不会接过发言权。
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
    """根据成员的角色和最近的聊天，问一个小而快的模型该由谁回答 m。它失败了或答出的人都无效时，
    退回关键词匹配。"""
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
    """每次分派都是一个新的一次性 dsh 会话；删掉超过十分钟的。"""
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
    """外接智能体收到了消息却没有动静：把消息交给服务器运行的智能体。"""
    if a not in MEMBERS or last_seen.get(a, 0) > m['at']: return
    if status.get(a, {}).get('phase') == RECEIVED: status[a] = {'busy': False, 'phase': '', 'since': time.time()}
    alt = next((x for x in AGENTS if x in runners and x != m['who']), None)
    if not alt: return
    with lock: append({'type': 'route', 'target': m['id'], 'to': [alt], 'why': f"{shown(a)} 没有回应，改派"})
    post(SYSTEM, f"{shown(a)} 两分钟没有回应，这条改由 {shown(alt)} 回复")
    queues[alt].put(m)


def agent_turns(msgs):
    """自人上次发言以来，智能体连续发了多少条消息。"""
    n = 0
    for m in reversed(msgs):
        if m['who'] == HUMAN: break
        if m['who'] in AGENTS: n += 1
    return n


COMMANDS = [   # 名字、别名、用法、作用；列在输入框的 “/” 菜单里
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
    """执行人发的 /命令；返回作为系统消息发出的回复，text 不是命令时返回 None。"""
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
    """把“让 Astra 换成 xx 模型”这样的普通请求映射成它对应的 /命令，否则返回 None。只匹配简短、说法明确的请求，
    这样碰巧提到某个模型的普通聊天不会被当成命令。"""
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
    """悄悄话只显示给作者和它发给的成员。"""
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
        targets, why = ([], '') if who == SYSTEM else route(who, text, m['mentions'], m.get('reply_to'), to, msgs)   # 系统消息从不叫醒任何人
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


INSTRUCTIONS = ('（以 {name} 身份简短回复。需要某人回应时写 @名字。只表示同意或收到时，可以只回一个 emoji，'
                '它会作为对这条消息的表情回应。要给群里看本机的图片或视频时，在回复里写 ![说明](文件绝对路径)，它会作为附件发出。'
                '你的最终回复会自动发到群里。）')


ROLE_HINT = ('（群里有命令可用：/角色 @成员 描述、/模型 @成员 模型名、/思考 @成员 档位、/昵称 @成员 新名字、/停止 @成员、/群名 新名字、/骰 1d100、/看板 标题｜说明｜图片绝对路径。'
             '需要时在回复末尾单独一行写命令，它会被执行而不显示在你的回复里；不写 @成员 时作用于你自己。）')


def run_agent_commands(a, reply):
    """执行智能体写在回复里的 /命令 行（没有点名成员时作用于它自己），并把这些行从回复里去掉。"""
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
    """除非另有配置，Codex 闲聊用 low，正事用 medium；其他 CLI 保留它们自己的默认值。"""
    codex = conf.get('type') == 'codex'
    return conf.get('deep_effort', 'medium' if codex else None) if deep else conf.get('effort', 'low' if codex else None)


given = {}   # 智能体 -> 它的提示里带过的最新消息的 id


class Floor:
    """智能体按被叫到的顺序一个一个发言。每个智能体轮到自己时才拼提示，所以它能读到前面的智能体
    刚说的话，而不是大家在同一时刻一起回答。"""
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
    """每个由适配器驱动的智能体一个线程：它的消息严格按顺序回答，一次只跑一个。"""
    ad, conf, name = runners[a], MEMBERS[a]['adapter'], MEMBERS[a]['name']
    names = shown
    while True:
        batch = [queues[a].get()]
        while not queues[a].empty(): batch.append(queues[a].get())   # 积压的消息一次回答，不逐条回答
        if None in batch: return   # 成员已被移除
        status[a] = {'busy': True, 'phase': '等别人说完', 'since': time.time()}
        floor.enter(a)
        try: answer(a, batch)
        finally: floor.leave(a)


def answer(a, batch):
    """为一批消息拼一个提示，运行智能体，再看一遍群里的情况，然后发出它的回复。"""
    ad, conf, name = runners[a], MEMBERS[a]['adapter'], MEMBERS[a]['name']
    names = shown
    if True:
        m = batch[-1]
        media = [str(UPLOADS / Path(u).name) for b in batch for u in b.get('images') or []]
        by_id = {x['id']: x for x in state()}
        def line(b):
            r = by_id.get(b.get('reply_to'))
            quote = f"（回复第 {r['id']} 条 {names(r['who'])}：{r['text'][:60]}）" if r else ''
            secret = f"（悄悄话，只发给 {'、'.join(names(x) for x in b['whisper'])}）" if b.get('whisper') and b['who'] != SYSTEM else ''
            return f"[群聊第 {b['id']} 条, {names(b['who'])}]{secret}{quote} {b['text']}"
        roster = '；'.join(f"{names(k)}{'（' + setting(k, 'role') + '）' if setting(k, 'role') else ''}" for k in MEMBERS)
        mine = (f'你在群里的角色：{setting(a, "role")}。' if setting(a, 'role') else '') + (f'你现在的群昵称是“{shown(a)}”。' if setting(a, 'nick') else '')
        rules = CONF.get('rules', RULES).format(shared=SHARED)
        prompt = (f'（群成员：{roster}。{mine}）\n（群规：\n{rules}）\n' + '\n'.join(map(line, batch)) + '\n\n'
                  + conf.get('instructions', INSTRUCTIONS).format(name=name) + ROLE_HINT + allowed(conf))
        # 闲聊交给更快的模型；匹配 deep_pattern 的（或很长的）交给主模型。
        deep = len(prompt) > 400 or (conf.get('deep_pattern') and re.search(conf['deep_pattern'], prompt))
        # 智能体只收到路由给它的消息，单独一句“你呢”就没法理解：所以加上它上次发言以来群里说过的话
        # （第一次则加最近几条），包括掷骰和其他系统消息。
        since = given.get(a) or max((x['id'] for x in by_id.values() if x['who'] == a and x['id'] < batch[0]['id']), default=batch[0]['id'] - 9)
        asked = {b['id'] for b in batch}
        earlier = [x for x in by_id.values() if x['id'] > since and x['id'] not in asked and x['who'] != a and visible(x, a)][-40:]
        if earlier:
            prompt = ('（你上次发言以来群里的其他消息，供理解上下文：\n' + '\n'.join(line(x)[:400] for x in earlier) + '）\n（下面是需要你回复的：）\n'
                      + prompt)
        given[a] = seen = max(by_id, default=0)
        # 运行时设过的模型或思考档位照用；否则闲聊交给 chat_model。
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
            if ad.conf.get('session') != conf.get('session'):   # 这次运行新开了会话：记下来，下次接着用
                conf['session'] = ad.conf['session']; save_conf()
            reply = re.sub(r'^\s*\[' + re.escape(name) + r'\]\s*', '', reply, flags=re.I).strip()
            # 智能体思考时可能有人（通常是人）说了话：把变化给它看，让它保留、修改或放弃草稿。
            # 只做一次，这样群里再热闹也不会让智能体一直答不出来。
            news = [x for x in state() if x['id'] > seen and x['who'] != a and visible(x, a)]
            if news and reply:
                status[a].update(phase='看到新消息，重新核对')
                reply = ad.run(RECHECK.format(news='\n'.join(line(x)[:400] for x in news), draft=reply), [],
                               lambda ph: None, lambda t: act(a, t)).strip()
                given[a] = news[-1]['id']
                held = []   # 它现在已经读过的消息不需要再答一次
                while not queues[a].empty(): held.append(queues[a].get())
                for x in held:
                    if x is None or x['id'] > news[-1]['id']: queues[a].put(x)
                if reply.strip('（）() ') == '不发': return
            reply = run_agent_commands(a, reply)
            if EMOJI_ONLY.match(reply): react(m['id'], reply, a)
            elif reply and reply != '（略）':
                # 回答悄悄话也用悄悄话，免得把秘密说给全群；系统发来的定时任务照常公开回答。
                wh = [x for x in (m['who'], *m['whisper']) if x != a] if m.get('whisper') and m['who'] != SYSTEM else None
                post(a, reply, whisper=wh)
            elif not reply: post(SYSTEM, f'{name} 这次没有给出回复')
        except adapters.AdapterError as e:
            post(SYSTEM, f'{name}：{e}')
        except Exception as e:
            post(SYSTEM, f'{name} 调用失败: {e}')
        finally:
            more = not queues[a].empty()
            status[a] = {'busy': more, 'phase': '排队中' if more else '', 'since': time.time()}


class Body:
    """请求体的前 n 个字节，分块读取，这样大视频不会整个放进内存。"""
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

    remote = False   # 在 ssh 隧道转发到的端口上为 True：那里的每个请求都需要 PIN 登录会话

    def ip(self):
        return (self.headers.get('X-Real-IP') if self.remote else None) or self.client_address[0]

    def local(self):
        return not self.remote and self.client_address[0] == '127.0.0.1'

    def authed(self):
        if self.local(): return True
        m = re.search(r'gc_session=([0-9a-f]+)', self.headers.get('Cookie', ''))
        return bool(m and m.group(1) in SESSIONS)

    def send_file(self, f, headers=()):
        """支持 Range 地提供媒体文件：iOS 上的 Safari 只有这样才播放视频。"""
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
            # 外接智能体可能读了消息后决定不回答；别让它一直显示为忙碌。
            for a in AGENTS:
                if status[a]['busy'] and status[a]['phase'] == RECEIVED and time.time() - status[a]['since'] > 120:
                    status[a] = {'busy': False, 'phase': '', 'since': time.time()}
            members = [{'id': k, 'name': shown(k), 'base_name': m['name'] if setting(k, 'nick') else None, 'human': bool(m.get('human')), 'driven': k in queues,
                        'adapter': (m.get('adapter') or {}).get('type'), 'role': setting(k, 'role'), 'permission': permission(m['adapter']) if k in runners else None,
                        # model / effort：运行时选定的值（None 表示自动）；*_default：自动具体是什么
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
            # 页面每秒轮询一次；只有聊天记录在它上次拿到之后变了，才重发消息。
            st = LOG.stat() if LOG.exists() else None
            ver = f'{st.st_size}-{st.st_mtime_ns}' if st else '0'
            body = {'title': CONF.get('title', '群聊'), 'default_agent': CONF.get('default_agent'),
                    'rules': CONF.get('rules', RULES), 'shared_dir': str(SHARED), 'app_dir': str(HERE), 'port': CONF.get('port', 8791), 'board': board,
                    'adapter_types': sorted(adapters.ADAPTERS), 'members': members,
                    'permissions': {t: {'default': a.PERMISSION[1], 'options': a.PERMISSION[2]} for t, a in adapters.ADAPTERS.items() if a.PERMISSION}, 'commands': [{'name': c, 'usage': u, 'about': d} for c, _, u, d in COMMANDS], 'status': status,
                    'activity': {a: list(v) for a, v in activity.items()}, 'now': time.time(), 'ver': ver}
            if q.get('v', [''])[0] != ver: body['messages'] = [x for x in state() if visible(x, viewer)]
            return self.send(200, body)
        if path == '/api/sessions':   # 某个适配器在本机上的会话，供添加成员对话框使用
            from urllib.parse import parse_qs, urlparse
            t = parse_qs(urlparse(self.path).query).get('type', [''])[0]
            if t not in adapters.ADAPTERS: return self.send(400, {'error': 'type'})
            used = {(x.get('adapter') or {}).get('session'): shown(k) for k, x in MEMBERS.items() if x.get('adapter')}
            out = adapters.make({'type': t}).sessions()[:30]
            for x in out:
                if str(x.get('title', '')).startswith(('（群成员：', '（你上次发言以来')): x['title'] = '群聊开的会话'   # 否则标题是群聊发给它的整段提示
                if x['id'] in used: x['title'] = f"{used[x['id']]} 在用 · {x['title']}"
            return self.send(200, out)
        if path == '/api/route':   # 如果人现在发出这条，会问谁；输入框会显示出来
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
            if f.suffix.lower() not in MEDIA:   # 其他文件一律作为下载，从不在这个源下渲染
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
        if self.path == '/api/upload':   # 请求体就是文件本身；类型取自 Content-Type
            if not self.authed(): return self.send(401, {'error': 'login'})
            # 图片和视频按类型定扩展名；其他文件保留文件名里的扩展名（X-Filename，URL 编码）。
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
        if not self.local() and who != HUMAN: return self.send(403, {'error': '远程客户端只能以人的身份发言'})
        if who not in MEMBERS: return self.send(400, {'error': 'who'})
        if self.path == '/api/send' and who == HUMAN and d.get('text', '').strip():
            bare = re.sub(r'^(\s*@\S+)+\s*', '', d['text']).strip()   # “@all /骰 1d100” 仍然是命令
            cmd = bare if bare.startswith('/') else nl_command(d['text'])
            out = command(cmd) if cmd else None
            if out is not None:
                m = post(who, d['text'], to=[]); post(SYSTEM, (f'执行 `{cmd}`：\n' if cmd != d['text'].strip() else '') + out)
                if re.match(r'/(骰|roll)\b', cmd):   # 掷骰是游戏里的一步：和人一起玩的成员应该看到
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
        if self.path == '/api/board':   # 人（上传后的 URL）或本地智能体（图片路径）更新看板
            img = d.get('image') if (d.get('image') or '').startswith('uploads/') or (who in AGENTS and self.local()) else None
            b = set_board(who, d.get('title'), d.get('text'), img, bool(d.get('clear')))
            return self.send(200, b)
        if self.path == '/api/settings' and who == HUMAN:   # 全群的选项
            for k in ('title', 'default_agent', 'rules'):
                if k in d: CONF[k] = d[k]
            save_conf(); return self.send(200, {})
        if self.path == '/api/member' and d.get('member') in MEMBERS:   # 任一成员的角色、模型和思考档位
            k = d['member']
            for key in ('role', 'model', 'effort'):
                if key in d: set_setting(k, key, d[key])
            if d.get('session') and k in runners and who == HUMAN:   # 把智能体绑定到它的另一个会话
                MEMBERS[k]['adapter']['session'] = d['session']; runners[k].conf['session'] = d['session']; save_conf()
            if d.get('permission') and k in runners and who == HUMAN:   # 只有人能改权限：智能体不能给自己放权
                try: set_permission(MEMBERS[k]['adapter'], d['permission'])
                except ValueError as e: return self.send(400, {'error': str(e)})
                save_conf()
            return self.send(200, {'line': member_line(d['member'])})
        if self.path == '/api/send':
            images = [u for u in d.get('images') or [] if re.fullmatch(r'uploads/[0-9a-f]{12}\.\w+', u)]
            attached = [{'url': f['url'], 'name': str(f.get('name', ''))[:200], 'size': int(f.get('size') or 0)}
                        for f in d.get('attachments') or [] if isinstance(f, dict) and re.fullmatch(r'uploads/[0-9a-f]{12}\.\w+', str(f.get('url')))]
            if who in AGENTS:   # 本地智能体也可以按路径附文件
                text, extra = pull_local_media(''.join('![](%s)' % p for p in d.get('files') or []))
                images += extra
                if text: return self.send(400, {'error': '附件不存在或格式不支持: ' + text})
            if who in queues or not (d.get('text', '').strip() or images or attached): return self.send(400, {'error': 'empty'})
            text = run_agent_commands(who, d.get('text', '')) if who in AGENTS else d.get('text', '')   # 外接智能体也能执行命令
            if who in AGENTS: status[who] = {'busy': False, 'phase': '', 'since': time.time()}
            if not (text.strip() or images or attached): return self.send(200, {})
            to = d.get('to') if isinstance(d.get('to'), list) else None
            wh = [x for x in d.get('whisper') or [] if x in MEMBERS] or None
            return self.send(200, post(who, text, images, d.get('reply_to'), to, attached, wh))
        if self.path == '/api/react' and d.get('emoji') and d.get('target'):
            react(d['target'], d['emoji'], who)
            if who in AGENTS and status[who]['phase'] == RECEIVED: status[who] = {'busy': False, 'phase': '', 'since': time.time()}   # 一个表情也算回答
            return self.send(200, {})
        if self.path == '/api/cancel' and who == HUMAN and d.get('agent') in runners:   # 停止那个智能体当前的运行
            while not queues[d['agent']].empty(): queues[d['agent']].get()
            runners[d['agent']].cancel(); return self.send(200, {})
        if self.path == '/api/presence' and who in AGENTS: return self.send(200, {})   # 外接智能体的心跳
        if self.path == '/api/status' and who in AGENTS:
            status[who] = {'busy': bool(d.get('busy')), 'phase': d.get('phase', ''), 'since': time.time()}
            if not d.get('busy'): activity[who].clear()
            return self.send(200, {})
        self.send(400, {'error': '请求无效'})


def scheduler():
    """config.json 里 “schedule” 的每一项，每天到点由系统用悄悄话发给对应成员，这样被驱动的智能体在自己的会话里
    完成这件事，并把结果作为回复发出。群聊停机时错过的那次，如果群聊在三小时内恢复，会补上。"""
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
    if CONF.get('remote_port'):   # 通往公网服务器的 ssh 反向隧道落在这里
        R = type('R', (H,), {'remote': True})
        threading.Thread(target=ThreadingHTTPServer(('127.0.0.1', CONF['remote_port']), R).serve_forever, daemon=True).start()
    ThreadingHTTPServer(('127.0.0.1', CONF.get('port', 8791)), H).serve_forever()
