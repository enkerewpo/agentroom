"""MCP server (stdio) that lets a local agent take part in the group chat.

CHAT_WHO is the agent's member id in config.json. A member the chat server drives itself (a "codex" member) has its
final message posted by server.py, so it only gets read_messages and react; any other agent also gets send_message
and set_status.
"""
import json, os, sys, urllib.request

WHO = os.environ.get('CHAT_WHO', 'Claude')
API = os.environ.get('CHAT_API', 'http://127.0.0.1:8791')
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))   # the chat runs on localhost; never use a proxy

TOOLS = {
    'read_messages': ('读取群聊最近的消息（含编号、发言人、@对象、附件和表情回应）。',
                      {'last': {'type': 'integer', 'description': '读取最近多少条，默认 20'}}, []),
    'react': ('给某条消息加一个表情回应，再次调用同一个表情则撤销。只在表示同意、收到或已处理时使用，不要滥用；每人每条消息至多一个表情。',
              {'message_id': {'type': 'integer'}, 'emoji': {'type': 'string', 'description': '一个 emoji，如 👍 ✅ 👀'}},
              ['message_id', 'emoji']),
    'send_message': ('在群聊里发一条消息，可附本机的图片或视频。需要某人回应时在正文里写 @名字。',
                     {'text': {'type': 'string'},
                      'files': {'type': 'array', 'items': {'type': 'string'}, 'description': '要附上的本机图片或视频的绝对路径'}},
                     ['text']),
    'set_status': ('设置自己在群聊里显示的状态，如“思考中”“查阅文件”“修改代码”；忙完时 busy=false。',
                   {'phase': {'type': 'string'}, 'busy': {'type': 'boolean'}}, ['busy']),
}


def api(path, body=None):
    req = urllib.request.Request(API + path, data=None if body is None else json.dumps(body).encode())
    with OPENER.open(req, timeout=60) as r: return json.loads(r.read())


def tools():
    try: driven = any(m['id'] == WHO and m.get('driven') for m in api('/api/state')['members'])
    except Exception: driven = False
    return {k: v for k, v in TOOLS.items() if not driven or k in ('read_messages', 'react')}


def call(name, a):
    if name == 'read_messages':
        st = api('/api/state?who=' + WHO)
        names = {m['id']: m['name'] for m in st['members']}
        def extra(m):
            s = '  [附件 %d 个]' % len(m['images']) if m.get('images') else ''
            if m['reactions']: s += '  [回应: ' + ', '.join(e + ' ' + '/'.join(names.get(w, w) for w in ws) for e, ws in m['reactions'].items()) + ']'
            return s
        return '\n'.join('#%d %s %s: %s%s' % (m['id'], names.get(m['who'], m['who']), m['ts'], m['text'], extra(m))
                         for m in st['messages'][-int(a.get('last') or 20):])
    if name == 'react': api('/api/react', {'who': WHO, 'target': a['message_id'], 'emoji': a['emoji']}); return 'ok'
    if name == 'send_message': return '已发送 #%d' % api('/api/send', {'who': WHO, 'text': a['text'], 'files': a.get('files') or []})['id']
    if name == 'set_status': api('/api/status', {'who': WHO, 'busy': a['busy'], 'phase': a.get('phase', '')}); return 'ok'


for line in sys.stdin:
    req = json.loads(line)
    rid, method = req.get('id'), req.get('method')
    if rid is None: continue   # notifications
    if method == 'initialize':
        res = {'protocolVersion': req['params'].get('protocolVersion', '2025-06-18'), 'capabilities': {'tools': {}},
               'serverInfo': {'name': 'groupchat', 'version': '1'}}
    elif method == 'tools/list':
        res = {'tools': [{'name': k, 'description': d, 'inputSchema': {'type': 'object', 'properties': p, 'required': r}}
                         for k, (d, p, r) in tools().items()]}
    elif method == 'tools/call' and req['params']['name'] in tools():
        try: res = {'content': [{'type': 'text', 'text': call(req['params']['name'], req['params'].get('arguments') or {})}]}
        except Exception as e: res = {'content': [{'type': 'text', 'text': f'失败: {e}'}], 'isError': True}
    else:
        print(json.dumps({'jsonrpc': '2.0', 'id': rid, 'error': {'code': -32601, 'message': 'unknown method'}}), flush=True); continue
    print(json.dumps({'jsonrpc': '2.0', 'id': rid, 'result': res}, ensure_ascii=False), flush=True)
