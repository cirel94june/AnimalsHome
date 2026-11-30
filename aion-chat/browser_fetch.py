"""Candidate public-resource broker primitive, not an enabled service.
All TLS requests go to a validated numeric IPv4 address; SNI and certificate
validation still use the approved hostname. No cookies, redirects or proxy.
"""
import http.client
import ipaddress
import socket
import ssl
from urllib.parse import urlsplit

from browser_pilot import PilotError, Resource

MAX_BYTES = 2_000_000


def public_addresses(rows, *, protected_ips=()):
    protected = {ipaddress.ip_address(ip) for ip in protected_ips}
    addresses = []
    for row in rows:
        ip = ipaddress.ip_address(row[4][0])
        if (ip.version != 4 or not ip.is_global or ip.is_multicast or ip in protected):
            raise PilotError('域名解析到受保护地址')
        if str(ip) not in addresses:
            addresses.append(str(ip))
    if not addresses:
        raise PilotError('域名没有可用的公开 IPv4 地址')
    return addresses


class PinnedHTTPS(http.client.HTTPSConnection):
    def __init__(self, host, ip):
        super().__init__(host, 443, timeout=5, context=ssl.create_default_context())
        self.ip = ip

    def connect(self):
        # Never resolve the hostname again after the address was checked.
        raw = socket.create_connection((self.ip, 443), self.timeout)
        try:
            self.sock = self._context.wrap_socket(raw, server_hostname=self.host)
        except BaseException:
            raw.close()
            raise


def fetch_public(policy, url, method, *, protected_hosts=(), protected_ips=(), resolve=socket.getaddrinfo, connect=PinnedHTTPS):
    if method not in ('GET', 'HEAD'):
        raise PilotError('仅允许读取请求')
    parsed = urlsplit(policy.url(url))
    host = parsed.hostname
    if host in {h.lower().rstrip('.') for h in protected_hosts}:
        raise PilotError('禁止访问受保护服务')
    addresses = public_addresses(resolve(host,443,socket.AF_INET,socket.SOCK_STREAM), protected_ips=protected_ips)
    conn = connect(host, addresses[0])
    try:
        path = parsed.path + ('?' + parsed.query if parsed.query else '')
        conn.request(method, path, headers={'Accept-Encoding':'identity','User-Agent':'AnimalsHome public reading pilot','Connection':'close'})
        response = conn.getresponse()
        if not 200 <= response.status < 300:
            raise PilotError('网站返回非成功状态，暂不跟随跳转')
        if response.getheader('Content-Encoding','identity').lower() not in ('identity',''):
            raise PilotError('暂不支持压缩资源')
        size = response.getheader('Content-Length')
        if size is not None and (not size.isdigit() or int(size)>MAX_BYTES):
            raise PilotError('资源超过大小上限')
        body = response.read(MAX_BYTES+1)
        if len(body)>MAX_BYTES:
            raise PilotError('资源超过大小上限')
        return Resource(response.status,response.getheader('Content-Type','application/octet-stream'),body)
    finally:
        conn.close()
