import socket
import unittest
from unittest.mock import Mock
from browser_pilot import Policy, PilotError
from browser_fetch import public_addresses, fetch_public, MAX_BYTES


def address(ip):
    return (socket.AF_INET,socket.SOCK_STREAM,6,'',(ip,443))


class FetchTests(unittest.TestCase):
    def test_mixed_dns_fails_closed(self):
        for ip in ('127.0.0.1','10.0.0.1','169.254.169.254','100.64.0.1','224.0.0.1','0.0.0.0'):
            with self.assertRaises(PilotError):public_addresses([address('8.8.8.8'),address(ip)])
        with self.assertRaises(PilotError):public_addresses([address('8.8.8.8')],protected_ips=['8.8.8.8'])

    def test_checked_address_and_no_credentials(self):
        conn=Mock(); response=conn.getresponse.return_value
        response.status=200;response.getheader.side_effect=lambda key,default=None: default
        response.read.return_value=b'body';connect=Mock(return_value=conn)
        resolver=Mock(return_value=[address('8.8.8.8')])
        result=fetch_public(Policy(['example.org']),'https://example.org/path?x=1','GET',resolve=resolver,connect=connect)
        self.assertEqual(result.body,b'body')
        connect.assert_called_once_with('example.org','8.8.8.8')
        self.assertEqual(conn.request.call_args.args,('GET','/path?x=1'))
        self.assertNotIn('Cookie',conn.request.call_args.kwargs['headers'])
        response.read.assert_called_once_with(MAX_BYTES+1)
        conn.close.assert_called_once()

    def test_reject_redirect_and_protected_host(self):
        conn=Mock();conn.getresponse.return_value.status=302
        connect=Mock(return_value=conn);resolver=Mock(return_value=[address('8.8.8.8')])
        policy=Policy(['example.org'])
        with self.assertRaises(PilotError):fetch_public(policy,'https://example.org/','GET',resolve=resolver,connect=connect)
        conn.getresponse.return_value.read.assert_not_called()
        conn.close.assert_called_once()
        resolver.reset_mock()
        with self.assertRaises(PilotError):fetch_public(policy,'https://example.org/','GET',protected_hosts=['example.org'],resolve=resolver,connect=connect)
        resolver.assert_not_called()
        with self.assertRaises(PilotError):fetch_public(policy,'https://example.org/','POST',resolve=resolver,connect=connect)
        resolver.assert_not_called()

    def test_body_cap(self):
        conn=Mock();response=conn.getresponse.return_value;response.status=200
        response.getheader.side_effect=lambda key,default=None: default
        response.read.return_value=b'x'*(MAX_BYTES+1)
        with self.assertRaises(PilotError):fetch_public(Policy(['example.org']),'https://example.org/','GET',resolve=lambda *args:[address('8.8.8.8')],connect=lambda *args:conn)
        conn.close.assert_called_once()
