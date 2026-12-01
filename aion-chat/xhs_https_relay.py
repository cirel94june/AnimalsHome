"""Restricted HTTPS CONNECT relay for an isolated browser.

The browser's namespace contains only loopback and a local proxy. The proxy
uses a dedicated Unix socket; the network broker validates public IPv4
addresses and connects to the selected numeric address, never to a second
DNS resolution. TLS and credentials stay end-to-end inside Chromium.
No public listener, TLS interception, request logging or arbitrary URL API.
"""
import asyncio
import ipaddress
import re
import socket
from dataclasses import dataclass

HOST = re.compile(r"[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?")
LIMIT = 4096
MAX_TUNNEL_BYTES = 16_000_000
TUNNEL_SECONDS = 90


class RelayDenied(RuntimeError):
    pass


@dataclass(frozen=True)
class Policy:
    hosts: frozenset
    protected_ips: frozenset = frozenset()

    def __post_init__(self):
        if not self.hosts or any(not isinstance(h,str) or not HOST.fullmatch(h) or "." not in h
                                 or h.endswith((".local",".internal",".localhost")) for h in self.hosts):
            raise RelayDenied("invalid_hosts")
        for host in self.hosts:
            try:
                ipaddress.ip_address(host)
            except ValueError:
                continue
            raise RelayDenied("invalid_hosts")
        for ip in self.protected_ips:
            ipaddress.ip_address(ip)

    def authority(self, value):
        if not isinstance(value,str) or value not in {h+":443" for h in self.hosts}:
            raise RelayDenied("destination_denied")
        return value[:-4]

    def address(self, rows):
        ips=[]
        protected={ipaddress.ip_address(x) for x in self.protected_ips}
        for row in rows:
            ip=ipaddress.ip_address(row[4][0])
            if ip.version != 4 or not ip.is_global or ip.is_multicast or ip in protected:
                raise RelayDenied("address_denied")
            ips.append(str(ip))
        if not ips:
            raise RelayDenied("address_denied")
        return ips[0]


def parse_connect(raw, policy):
    if len(raw)>LIMIT:
        raise RelayDenied("invalid_request")
    try:
        lines=raw.decode("ascii").split("\r\n")
        method,authority,version=lines[0].split(" ")
        if method!="CONNECT" or version not in {"HTTP/1.0","HTTP/1.1"} or lines[-2:]!=["",""]:
            raise ValueError()
        for header in lines[1:-2]:
            if ":" not in header or header[:1].isspace():
                raise ValueError()
            key,value=header.split(":",1)
            if key.lower() in {"content-length","transfer-encoding","proxy-authorization"}:
                raise ValueError()
        return policy.authority(authority)
    except (UnicodeError, ValueError):
        raise RelayDenied("invalid_request") from None


async def _header(reader):
    async with asyncio.timeout(5):
        raw=await reader.readuntil(b"\r\n\r\n")
        if len(raw)>LIMIT:
            raise RelayDenied("invalid_request")
        return raw


async def _close(writer):
    if writer is not None:
        writer.close()
        try:
            await asyncio.wait_for(writer.wait_closed(),2)
        except (OSError, asyncio.TimeoutError):
            pass


async def _pump(reader,writer,budget):
    while True:
        chunk=await reader.read(32768)
        if not chunk:
            return
        budget[0]-=len(chunk)
        if budget[0]<0:
            raise RelayDenied("tunnel_budget")
        writer.write(chunk)
        await writer.drain()


async def _tunnel(a,aw,b,bw):
    budget=[MAX_TUNNEL_BYTES]
    tasks=[asyncio.create_task(_pump(a,bw,budget)),asyncio.create_task(_pump(b,aw,budget))]
    try:
        async with asyncio.timeout(TUNNEL_SECONDS):
            done,_=await asyncio.wait(tasks,return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks,return_exceptions=True)


async def _reject(writer):
    try:
        writer.write(b"HTTP/1.1 403 Forbidden\r\nConnection: close\r\nContent-Length: 0\r\n\r\n")
        await writer.drain()
    except OSError:
        pass


async def broker(reader,writer,policy,*,resolve=None,connect=asyncio.open_connection):
    """One bounded tunnel. Only the broker can resolve or reach the internet."""
    upstream=None
    started=False
    try:
        host=parse_connect(await _header(reader),policy)
        if resolve is None:
            rows=await asyncio.wait_for(asyncio.get_running_loop().getaddrinfo(host,443,
                family=socket.AF_INET,type=socket.SOCK_STREAM),5)
        else:
            rows=await asyncio.wait_for(resolve(host,443),5)
        ip=policy.address(rows)
        other,upstream=await asyncio.wait_for(connect(ip,443),5)
        writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        await writer.drain()
        started=True
        await _tunnel(reader,writer,other,upstream)
    except (RelayDenied,OSError,ValueError,asyncio.TimeoutError,asyncio.IncompleteReadError,asyncio.LimitOverrunError):
        if not started:
            await _reject(writer)
    finally:
        await _close(upstream)
        await _close(writer)


async def relay(reader,writer,policy,broker_socket):
    """Loopback endpoint inside the private network namespace."""
    upstream=None
    started=False
    try:
        host=parse_connect(await _header(reader),policy)
        other,upstream=await asyncio.wait_for(asyncio.open_unix_connection(broker_socket,limit=LIMIT),5)
        upstream.write(("CONNECT "+host+":443 HTTP/1.1\r\n\r\n").encode("ascii"))
        await upstream.drain()
        reply=await _header(other)
        if reply!=b"HTTP/1.1 200 Connection Established\r\n\r\n":
            raise RelayDenied("broker_denied")
        writer.write(reply)
        await writer.drain()
        started=True
        await _tunnel(reader,writer,other,upstream)
    except (RelayDenied,OSError,ValueError,asyncio.TimeoutError,asyncio.IncompleteReadError,asyncio.LimitOverrunError):
        if not started:
            await _reject(writer)
    finally:
        await _close(upstream)
        await _close(writer)
