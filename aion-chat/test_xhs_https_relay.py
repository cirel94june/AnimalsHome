"""Boundary checks for the dedicated HTTPS relay; no public network calls."""
import asyncio
import unittest
from unittest.mock import AsyncMock
from xhs_https_relay import Policy, RelayDenied, parse_connect, broker

POLICY=Policy(frozenset({"www.rednote.com"}),frozenset({"8.8.8.8"}))

def header(authority="www.rednote.com:443",method="CONNECT"):
    return f"{method} {authority} HTTP/1.1\r\nHost: {authority}\r\n\r\n".encode()

class FakeWriter:
    def __init__(self):self.body=b"";self.closed=False
    def write(self,data):self.body+=data
    async def drain(self):pass
    def close(self):self.closed=True
    async def wait_closed(self):pass

class PolicyTests(unittest.TestCase):
    def test_exact_host_only(self):
        self.assertEqual(parse_connect(header(),POLICY),"www.rednote.com")
        for host in ("rednote.com:443","www.rednote.com:80","www.rednote.com.evil:443",
                     "127.0.0.1:443","www.rednote.com@evil.com:443","www.rednote.com:443/"):
            with self.subTest(host=host),self.assertRaises(RelayDenied):
                parse_connect(header(host),POLICY)
    def test_method_and_request_body_rejected(self):
        with self.assertRaises(RelayDenied):parse_connect(header(method="GET"),POLICY)
        with self.assertRaises(RelayDenied):parse_connect(b"CONNECT www.rednote.com:443 HTTP/1.1\r\nContent-Length: 1\r\n\r\n",POLICY)
    def test_every_dns_address_checked(self):
        def rows(*ips):return [(None,None,None,None,(ip,443)) for ip in ips]
        self.assertEqual(POLICY.address(rows("1.1.1.1")),"1.1.1.1")
        for addr in ("127.0.0.1","169.254.169.254","10.0.0.1","192.168.1.2","100.64.0.1","8.8.8.8","::1","224.0.0.1"):
            with self.subTest(addr=addr),self.assertRaises(RelayDenied):
                POLICY.address(rows("1.1.1.1",addr))

class BrokerTests(unittest.IsolatedAsyncioTestCase):
    async def test_denied_host_no_dns_or_network(self):
        r=asyncio.StreamReader();r.feed_data(header("evil.com:443"));r.feed_eof()
        w=FakeWriter();resolve=AsyncMock();connect=AsyncMock()
        await broker(r,w,POLICY,resolve=resolve,connect=connect)
        self.assertIn(b"403",w.body)
        resolve.assert_not_awaited();connect.assert_not_awaited()
    async def test_private_dns_no_connect(self):
        r=asyncio.StreamReader();r.feed_data(header());r.feed_eof()
        w=FakeWriter();resolve=AsyncMock(return_value=[(None,None,None,None,("127.0.0.1",443))]);connect=AsyncMock()
        await broker(r,w,POLICY,resolve=resolve,connect=connect)
        self.assertIn(b"403",w.body)
        connect.assert_not_awaited()
    async def test_connects_to_pinned_numeric_ip(self):
        r=asyncio.StreamReader();r.feed_data(header());r.feed_eof()
        w=FakeWriter();other=asyncio.StreamReader();other.feed_eof()
        remote=FakeWriter()
        resolve=AsyncMock(return_value=[(None,None,None,None,("1.1.1.1",443))])
        connect=AsyncMock(return_value=(other,remote))
        await broker(r,w,POLICY,resolve=resolve,connect=connect)
        connect.assert_awaited_once_with("1.1.1.1",443)
        self.assertIn(b"200",w.body)
        self.assertTrue(w.closed and remote.closed)
