"""Add an agent to the chat with one of its existing sessions on this machine.

  python3 join.py codex                      list recent Codex sessions
  python3 join.py claude-code 3 --as claude --name Claude
                                             bind session #3 to member "claude" in config.json (created if missing)
Restart server.py afterwards. Members without an adapter join on their own through the HTTP API or mcp_chat.py.
"""
import argparse, json, os
from pathlib import Path
import adapters

ap = argparse.ArgumentParser()
ap.add_argument('type', choices=sorted(adapters.ADAPTERS))
ap.add_argument('pick', nargs='?', type=int, help='number from the listing')
ap.add_argument('--as', dest='member'); ap.add_argument('--name'); ap.add_argument('--cwd')
a = ap.parse_args()
sessions = adapters.make({'type': a.type}).sessions()
if a.pick is None:
    if not sessions: print('this adapter cannot list sessions; put the session id into config.json by hand')
    for i, s in enumerate(sessions, 1): print(f"{i:2}  {s['id']}  {s['title']}")
    raise SystemExit
s = sessions[a.pick - 1]
path = Path(os.environ.get('CHAT_CONFIG', Path(__file__).with_name('config.json')))
conf = json.loads(path.read_text())
mid = a.member or a.type
m = next((m for m in conf['members'] if m['id'] == mid), None)
if not m: m = {'id': mid, 'name': a.name or mid}; conf['members'].append(m)
if a.name: m['name'] = a.name
m['adapter'] = dict(m.get('adapter') or {}, type=a.type, session=s['id'], **({'cwd': a.cwd} if a.cwd else {}))
path.write_text(json.dumps(conf, ensure_ascii=False, indent=1))
print(f"{m['name']} now answers through {a.type} session {s['id']}")
