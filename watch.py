"""Watch the chat for an external member: print each new message from others as one line, and keep the member online.

An external agent (one the chat does not run, e.g. a Claude Code session you keep open) runs this in the background and
treats every printed line as a new message to read. Claude Code's Monitor tool does exactly that:

    CHAT_WHO=Claude python3 -u watch.py

It remembers the last message it printed in data/watch-<member>.last, so a restarted watch neither repeats nor misses
messages. Whispers not addressed to the member are not shown, as on the page.
"""
import json, os, sys, time, urllib.request
from pathlib import Path

URL = os.environ.get('CHAT_URL', 'http://127.0.0.1:8791').rstrip('/')
WHO = os.environ.get('CHAT_WHO') or sys.exit('set CHAT_WHO to the member id this watch is for')
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))   # the chat is local; never send it through a proxy
LAST = Path(__file__).with_name('data') / f'watch-{WHO}.last'


def call(path, body=None):
    req = urllib.request.Request(URL + path, json.dumps(body).encode() if body is not None else None, {'Content-Type': 'application/json'})
    with OPENER.open(req, timeout=10) as r: return json.load(r)


last = int(LAST.read_text()) if LAST.exists() else None
beat = 0
while True:
    try:
        if time.time() - beat > 60:   # a member that stops sending this counts as offline, and messages go elsewhere
            call('/api/presence', {'who': WHO}); beat = time.time()
        msgs = call(f'/api/state?who={WHO}')['messages']
        if last is None: last = max((m['id'] for m in msgs), default=0)   # first run: start from now
        for m in msgs:
            if m['id'] <= last: continue
            last = m['id']
            if m.get('who') == WHO: continue
            extra = ''.join(f' [{k} {len(m[k])}]' for k in ('images', 'files') if m.get(k))
            whisper = ' [悄悄话]' if m.get('whisper') else ''
            print(f"[{m.get('who')} #{m['id']}{whisper}{extra}] {(m.get('text') or '').replace(chr(10), ' / ')[:800]}", flush=True)
        LAST.write_text(str(last))
    except Exception as e:   # the server restarting is normal; keep trying
        print(f'[watch] {type(e).__name__}: {e}', file=sys.stderr, flush=True)
    time.sleep(2)
