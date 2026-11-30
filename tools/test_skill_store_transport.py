"""Only the Store subprocess network scope; no Apple requests."""
import base64
import io
import json
import importlib.util
import os
from pathlib import Path
import socket
import unittest
from unittest.mock import patch, MagicMock

import requests
import urllib3.util.connection

spec = importlib.util.spec_from_file_location('store_transport', Path(__file__).with_name('skill-store-transport.py'))
transport = importlib.util.module_from_spec(spec)
spec.loader.exec_module(transport)


class StoreTransportTests(unittest.TestCase):
    def test_signed_request_keeps_exact_endpoint_body_and_session(self):
        body = b'<plist version="1.0"><dict><key>signed</key><string>exact bytes</string></dict></plist>'
        for endpoint in ('https://auth.itunes.apple.com/auth/v1/native/fast/',
                         'https://buy.itunes.apple.com/WebObjects/MZFinance.woa/wa/authenticate'):
            with self.subTest(endpoint=endpoint):
                message = {'method': 'POST', 'url': endpoint,
                           'headers': {'X-Apple-ActionSignature': 'test-signature', 'Cookie': 'test=session'},
                           'body': base64.b64encode(body).decode()}
                session = MagicMock()
                response = session.request.return_value.__enter__.return_value
                response.status_code = 204
                response.iter_content.return_value = []
                response.raw.headers = {}
                with patch.object(transport.requests, 'Session', return_value=session) as factory, \
                        patch.object(transport, 'configure_transport'), \
                        patch.dict(os.environ, {'APPLESERVICES_ACTIVATION_IPV4': ''}), \
                        patch.object(transport.sys, 'stdin', io.StringIO(json.dumps(message))), \
                        patch.object(transport.sys, 'stdout', io.StringIO()):
                    transport.main()
                factory.assert_called_once_with()
                session.get.assert_not_called()
                args, kwargs = session.request.call_args
                self.assertEqual(('POST', endpoint), args)
                self.assertEqual(body, kwargs['data'])
                self.assertEqual('test-signature', kwargs['headers']['X-Apple-ActionSignature'])
                self.assertEqual('test=session', kwargs['headers']['Cookie'])
                self.assertFalse(kwargs['allow_redirects'])

    def test_pinned_socket_preserves_url_host_and_never_uses_fake_dns(self):
        with patch.object(socket, 'getaddrinfo', return_value=[]) as original:
            transport.pin_direct_addresses({'buy.itunes.apple.com': '17.1.2.3'})
            socket.getaddrinfo('buy.itunes.apple.com',443)
            original.assert_called_once_with('17.1.2.3',443,socket.AF_INET,0,0,0)
            with self.assertRaisesRegex(ValueError,'unpinned'):
                socket.getaddrinfo('unknown.invalid',443)
        for address in ('198.18.0.128','127.0.0.1','::1'):
            with self.assertRaises(ValueError):
                transport.pin_direct_addresses({'buy.itunes.apple.com':address})

    def test_ipv4_child_ignores_proxy_marker_and_environment(self):
        with patch.dict(os.environ, {'APPLESERVICES_ACTIVATION_IPV4': '1', 'HTTPS_PROXY': 'http://unused.invalid'}), \
                patch.object(transport.PROXY_MARKER.__class__, 'is_file', return_value=True), \
                patch.object(urllib3.util.connection, 'allowed_gai_family'):
            with requests.Session() as session:
                session.proxies['https'] = 'http://unused.invalid'
                transport.configure_transport(session)
                self.assertFalse(session.trust_env)
                self.assertFalse(session.proxies)
                self.assertEqual(socket.AF_INET, urllib3.util.connection.allowed_gai_family())

    def test_unscoped_transport_retains_existing_optional_proxy(self):
        with patch.dict(os.environ, {'APPLESERVICES_ACTIVATION_IPV4': ''}), \
                patch.object(transport.PROXY_MARKER.__class__, 'is_file', return_value=True):
            with requests.Session() as session:
                transport.configure_transport(session)
                self.assertEqual('http://127.0.0.1:10808', session.proxies['https'])


if __name__ == '__main__':
    unittest.main()
