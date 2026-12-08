"""用智能体在本机上已有的某个会话把它加进群聊。

  python3 join.py codex                      列出最近的 Codex 会话
  python3 join.py claude-code 3 --as claude --name Claude
                                             把第 3 个会话绑定到 config.json 里的成员 “claude”（没有就新建）
之后重启 server.py。没有适配器的成员通过 HTTP API 或 mcp_chat.py 自己加入。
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
