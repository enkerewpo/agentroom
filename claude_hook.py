"""Claude Code PreToolUse hook: report what Claude is about to do to the group chat's live activity panel.

Only a one-line summary (tool, file, command) is sent to the local chat server; nothing goes into the chat log.
Fails silently when the chat server is not running.
"""
import json, os, sys, urllib.request

sys.exit(0)   # no session reports through this hook any more; a running session keeps the hook it started with

try:
    d = json.load(sys.stdin)
    t, a = d.get('tool_name', ''), d.get('tool_input') or {}
    home = os.path.expanduser('~')
    short = lambda p: str(p).replace(home, '~')
    if t == 'Read': text = '读取 ' + short(a.get('file_path', ''))
    elif t in ('Edit', 'Write'): text = '修改 ' + short(a.get('file_path', ''))
    elif t == 'Bash': text = '执行 ' + (a.get('description') or a.get('command', ''))
    elif t == 'Grep': text = '搜索 ' + a.get('pattern', '')
    elif t == 'Glob': text = '查找文件 ' + a.get('pattern', '')
    elif t in ('Agent', 'Task'): text = '派出子任务 ' + a.get('description', '')
    elif t.startswith('mcp__'): text = '调用 ' + t.split('__')[-1]
    else: text = t
    req = urllib.request.Request('http://127.0.0.1:8791/api/activity',
                                 data=json.dumps({'who': os.environ.get('CHAT_WHO', 'Claude'), 'text': text}).encode())
    urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=1)
except Exception:
    pass
