"""Socket-activated public reading pilot, opt-in, no production route.

A root-owned deployment selects the exact allowed hosts. The renderer is in an
OS network namespace without external networking; only the broker may fetch.
Each systemd socket connection starts a bounded separate process.
"""
import asyncio
import base64
import json
import struct
import sys

from browser_pilot import Policy, PilotError, Resource, render
from browser_fetch import fetch_public, MAX_BYTES

BROKER_SOCKET = '/run/animalshome-browser-fetch.sock'
RENDER_SOCKET = '/run/animalshome-browser-render.sock'
REQUEST_MAX = 4096
FETCH_MAX = 2_700_000
RENDER_MAX = 1_500_000
EXECUTABLE = '/opt/animalshome-browser-pilot/browsers/chromium_headless_shell-1200/chrome-headless-shell-linux64/chrome-headless-shell'


def encode(message, limit):
    payload = json.dumps(message, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    if not payload or len(payload) > limit:
        raise PilotError('消息超过大小上限')
    return struct.pack('!I', len(payload)) + payload


def decode(body):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise PilotError('重复字段')
            result[key] = value
        return result
    data = json.loads(body, object_pairs_hook=unique)
    if not isinstance(data, dict):
        raise PilotError('无效消息')
    return data


def read_message(reader, limit):
    header = reader.read(4)
    if len(header) != 4:
        raise PilotError('消息不完整')
    n = struct.unpack('!I', header)[0]
    if not 0 < n <= limit:
        raise PilotError('消息大小无效')
    payload = reader.read(n)
    if len(payload) != n:
        raise PilotError('消息不完整')
    return decode(payload)


class Rejected(PilotError):
    """The peer returned a complete explicit rejection, not a transport failure."""


async def exchange(path, message, limit, *, timeout):
    async with asyncio.timeout(timeout):
        reader, writer = await asyncio.open_unix_connection(path)
        try:
            writer.write(encode(message, REQUEST_MAX))
            await writer.drain()
            n = struct.unpack('!I', await reader.readexactly(4))[0]
            if not 0 < n <= limit:
                raise PilotError('返回消息过大')
            response = decode(await reader.readexactly(n))
            if response.get('ok') is False:
                raise Rejected('读取服务拒绝或未完成请求')
            if response.get('ok') is not True:
                raise PilotError('读取服务返回格式异常')
            return response
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                # A socket-activated peer may reset during close. Do not mask
                # a complete reply or replace the original read/write error.
                pass


def validate_fetch(message, policy):
    if set(message) != {'url', 'method'} or message['method'] not in ('GET','HEAD'):
        raise PilotError('不支持的读取请求')
    return policy.url(message['url']), message['method']


def validate_render(message, policy):
    if set(message) != {'url', 'screenshot'} or type(message['screenshot']) is not bool:
        raise PilotError('无效浏览请求')
    return policy.url(message['url']), message['screenshot']


def config(path):
    with open(path, encoding='utf-8') as source:
        data = json.load(source)
    if set(data) != {'hosts','protected_hosts','protected_ips'} or not all(
        isinstance(data[k], list) and data[k] and all(isinstance(x,str) and x for x in data[k]) for k in data
    ):
        raise PilotError('缺少站点或受保护地址配置')
    import ipaddress
    for ip in data['protected_ips']:
        ipaddress.ip_address(ip)
    if set(h.lower().rstrip('.') for h in data['hosts']) & set(h.lower().rstrip('.') for h in data['protected_hosts']):
        raise PilotError('站点配置与保护名单冲突')
    return Policy(data['hosts']), data


def broker(message, policy, settings, *, fetch=fetch_public):
    url, method = validate_fetch(message, policy)
    r = fetch(policy,url,method,protected_hosts=settings['protected_hosts'],protected_ips=settings['protected_ips'])
    if not isinstance(r,Resource) or len(r.body)>MAX_BYTES or not 200<=r.status<300:
        raise PilotError('资源不可读取')
    return {'ok':True,'status':r.status,'content_type':r.content_type,'body':base64.b64encode(r.body).decode('ascii')}


async def render_request(message, policy, *, call=exchange, engine=render):
    url, screenshot = validate_render(message, policy)
    async def fetch(target, method):
        data=await call(BROKER_SOCKET,{'url':target,'method':method},FETCH_MAX,timeout=8)
        if set(data)!={'ok','status','content_type','body'} or type(data['status']) is not int or not isinstance(data['content_type'],str):
            raise PilotError('资源返回无效')
        body=base64.b64decode(data['body'],validate=True)
        if len(body)>MAX_BYTES:
            raise PilotError('资源超过大小限制')
        return Resource(data['status'],data['content_type'],body)
    r=await engine(url,policy=policy,fetch=fetch,executable_path=EXECUTABLE,screenshot=screenshot,sandbox=True)
    image=r.pop('screenshot')
    return {'ok':True,**r,'screenshot':base64.b64encode(image).decode('ascii') if image else None}


def serve(mode, config_path):
    limit=FETCH_MAX if mode=='fetch' else RENDER_MAX
    try:
        policy,settings=config(config_path)
        message=read_message(sys.stdin.buffer,REQUEST_MAX)
        if mode=='fetch':
            response=broker(message,policy,settings)
        elif mode=='render':
            response=asyncio.run(render_request(message,policy))
        else:
            raise PilotError('unknown mode')
        frame=encode(response,limit)
    except Exception as exc:
        # Only the error class is logged, never URL, page content, credentials, or raw exception.
        print('browser pilot stopped: '+type(exc).__name__,file=sys.stderr)
        frame=encode({'ok':False,'error':'读取未完成'},limit)
    sys.stdout.buffer.write(frame)
    sys.stdout.buffer.flush()


if __name__=='__main__':
    if len(sys.argv)!=3 or sys.argv[1] not in ('fetch','render'):
        raise SystemExit(2)
    serve(sys.argv[1],sys.argv[2])
