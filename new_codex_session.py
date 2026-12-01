"""Start a fresh, compact Codex session for a codex-driven member and point config.json at it.

A long-lived session grows with every turn (page images, file reads) until a single reply takes minutes.
The new session is seeded with the member's "seed" text from config.json and the last 40 chat messages.
Run: python3 new_codex_session.py <member-id>   (with server.py stopped; start it again afterwards)
"""
import json, subprocess, sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
CONF_FILE = HERE / 'config.json'
conf = json.loads(CONF_FILE.read_text())
member = next(m for m in conf['members'] if m['id'] == sys.argv[1])
cx = member.get('adapter') or member['codex']
names = {m['id']: m['name'] for m in conf['members']}
log = HERE / 'data' / 'chat.jsonl'
msgs = [json.loads(l) for l in log.read_text().splitlines() if l.strip()] if log.exists() else []
recent = [m for m in msgs if m.get('type', 'msg') == 'msg'][-40:]
history = '\n'.join('#%d %s: %s' % (m['id'], names.get(m['who'], m['who']), m['text'][:400].replace('\n', ' ')) for m in recent)
seed = cx.get('seed', '你是群聊成员 {name}。以下是最近的群聊记录，读完回复“已就绪”即可：\n{history}').format(name=member['name'], history=history)

cmd = ['codex', 'exec', '--json', '-c', 'model_reasoning_effort="medium"', '-s', 'read-only', '--skip-git-repo-check', seed]
if cx.get('model'): cmd[3:3] = ['-m', cx['model']]
p = subprocess.run(cmd, cwd=cx.get('cwd') or None, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=600)
tid = next((json.loads(l).get('thread_id') for l in p.stdout.splitlines() if '"thread.started"' in l), None)
if not tid: raise SystemExit('no thread id:\n' + p.stdout[-2000:] + p.stderr[-2000:])
cx['session'] = tid
CONF_FILE.write_text(json.dumps(conf, ensure_ascii=False, indent=1))
print('new session for', member['name'], tid)
