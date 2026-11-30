"""Direct HTTPS transport for the purchase skill; payloads stay on private pipes."""
import base64
import json
import os
import socket
import ipaddress
from pathlib import Path
import re
import sys
from urllib.parse import urlsplit

import requests
import urllib3.util.connection


PROXY_MARKER = Path(__file__).resolve().parents[1] / ".cache" / "store-proxy-10808.enabled"


def configure_transport(session):
    session.trust_env = False
    if os.environ.get('APPLESERVICES_ACTIVATION_IPV4') == '1':
        # This helper is a short-lived child, never the browser or global OS.
        urllib3.util.connection.allowed_gai_family = lambda: socket.AF_INET
        session.proxies.clear()
        return
    if PROXY_MARKER.is_file():
        proxy = "http://127.0.0.1:10808"
        session.proxies.update({"http": proxy, "https": proxy})


def main():
    message = json.load(sys.stdin)
    if os.environ.get('APPLESERVICES_ACTIVATION_IPV4') == '1':
        pin_direct_addresses(message.get('direct_ipv4', {}))
    endpoint = urlsplit(message["url"])
    allowed = endpoint.hostname in {
        "fpinit.itunes.apple.com", "s.mzstatic.com", "init.itunes.apple.com", "auth.itunes.apple.com",
        "buy.itunes.apple.com", "speedysub.itunes.apple.com"
    } or re.fullmatch(r"p[0-9]+-buy\.itunes\.apple\.com", endpoint.hostname or "")
    if endpoint.scheme != "https" or not allowed or endpoint.username or endpoint.fragment:
        raise ValueError("unsupported endpoint")
    headers = message["headers"]
    headers.pop("Content-Length", None)
    headers.pop("Accept-Encoding", None)
    data = base64.b64decode(message["body"] or "")
    # The caller owns the bag, signature and cookie session. Rewriting either
    # the endpoint or signed bytes here can invalidate that authentication.
    request_url = message["url"]
    session = requests.Session()
    configure_transport(session)
    with session.request(
        message["method"], request_url, headers=headers,
        data=data, allow_redirects=False,
        timeout=20, stream=True,
    ) as response:
        parts = []
        length = 0
        for part in response.iter_content(16384):
            length += len(part)
            if length > 2 * 1024 * 1024:
                raise ValueError("response too large")
            parts.append(part)
        result_headers = {
            name: response.raw.headers.getlist(name) for name in response.raw.headers
            if name.lower() not in {"content-length", "content-encoding", "transfer-encoding"}
        }
        json.dump({
            "status": response.status_code, "headers": result_headers,
            "body": base64.b64encode(b"".join(parts)).decode("ascii"),
        }, sys.stdout)
    session.close()


def pin_direct_addresses(addresses):
    if not addresses:
        raise ValueError('real IPv4 mapping missing')
    for host, value in addresses.items():
        allowed = host in {'fpinit.itunes.apple.com', 's.mzstatic.com', 'init.itunes.apple.com', 'auth.itunes.apple.com', 'buy.itunes.apple.com', 'speedysub.itunes.apple.com'} or re.fullmatch(r'p[0-9]+-buy\.itunes\.apple\.com', host)
        address = ipaddress.ip_address(value)
        if not allowed or address.version != 4 or not address.is_global or address in ipaddress.ip_network('198.18.0.0/15'):
            raise ValueError('invalid Store IPv4 mapping')
    original = socket.getaddrinfo
    def resolve(host, port, family=0, type=0, proto=0, flags=0):
        if host not in addresses:
            raise ValueError('unpinned Store hostname')
        return original(addresses[host], port, socket.AF_INET, type, proto, flags)
    socket.getaddrinfo = resolve


if __name__ == "__main__":
    try:
        main()
    except Exception:
        print('{"error":"direct-https-transport-failed"}')
        sys.exit(1)
