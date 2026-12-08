"""替外接成员盯着群聊：把别人的每条新消息打印成一行，并让这个成员保持在线。

外接智能体（群聊不负责运行的智能体，例如你一直开着的 Claude Code 会话）在后台运行它，
把打印出的每一行当作一条要读的新消息。Claude Code 的 Monitor 工具正是这样做的：

    CHAT_WHO=Claude python3 -u watch.py

它把最后打印的消息记在 data/watch-<member>.last 里，所以重启后既不重复也不漏消息。
不是发给这个成员的悄悄话不显示，和页面上一样。
"""
import json, os, sys, time, urllib.parse, urllib.request
from pathlib import Path

URL = (os.environ.get('CHAT_API') or os.environ.get('CHAT_URL') or 'http://127.0.0.1:8791').rstrip('/')   # 和 mcp_chat.py 一样用 CHAT_API；CHAT_URL 是旧名字
WHO = os.environ.get('CHAT_WHO') or sys.exit('set CHAT_WHO to the member id this watch is for')
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))   # 群聊在本机；绝不经过代理
LAST = Path(__file__).with_name('data') / f'watch-{WHO}.last'


def call(path, body=None):
    req = urllib.request.Request(URL + path, json.dumps(body).encode() if body is not None else None, {'Content-Type': 'application/json'})
    with OPENER.open(req, timeout=10) as r: return json.load(r)


last = int(LAST.read_text()) if LAST.exists() else None
beat = 0
while True:
    try:
        if time.time() - beat > 60:   # 不再发送这个的成员算作离线，消息会转给别人
            call('/api/presence', {'who': WHO}); beat = time.time()
        msgs = call('/api/state?who=' + urllib.parse.quote(WHO))['messages']
        if last is None: last = max((m['id'] for m in msgs), default=0)   # 第一次运行：从现在开始
        for m in msgs:
            if m['id'] <= last: continue
            last = m['id']
            if m.get('who') == WHO: continue
            extra = ''.join(f' [{k} {len(m[k])}]' for k in ('images', 'files') if m.get(k))
            whisper = ' [悄悄话]' if m.get('whisper') else ''
            print(f"[{m.get('who')} #{m['id']}{whisper}{extra}] {(m.get('text') or '').replace(chr(10), ' / ')[:800]}", flush=True)
        LAST.write_text(str(last))
    except Exception as e:   # 服务器重启是正常的；继续重试
        print(f'[watch] {type(e).__name__}: {e}', file=sys.stderr, flush=True)
    time.sleep(2)
