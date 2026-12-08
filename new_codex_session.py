"""为一个由 Codex 驱动的成员开一个精简的新 Codex 会话，并让 config.json 指向它。

长期使用的会话每轮都会变大（页面图片、读过的文件），直到一次回复就要几分钟。
新会话用 config.json 里这个成员的 “seed” 文字和最近 40 条群聊消息作开头。
运行：python3 new_codex_session.py <member-id>   （先停掉 server.py，完成后再启动）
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
