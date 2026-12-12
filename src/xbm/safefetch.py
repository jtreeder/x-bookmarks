"""Outbound HTTP for untrusted URLs (links inside tweets).

The service runs on a home LAN, so a tweet linking to http://192.168.0.1/...
must never make us touch the router. Every TCP connection - including each
redirect hop - is resolved, every resolved address must be globally routable,
and we connect to the *validated IP* (TLS SNI/Host still use the hostname).
That closes the DNS-rebinding gap that a check-then-connect approach leaves.
"""

from __future__ import annotations

import ipaddress
import socket
from collections.abc import Iterable
from urllib.parse import urljoin, urlsplit

import httpcore
import httpx

MAX_BYTES = 3_000_000
MAX_REDIRECTS = 5
UA = "Mozilla/5.0 (X11; Linux x86_64) xbm-bookmark-indexer/1.0 (+personal use)"


class BlockedDestination(httpx.TransportError):
    pass


def _check_ip(ip: str) -> None:
    addr = ipaddress.ip_address(ip)
    if getattr(addr, "ipv4_mapped", None):
        addr = addr.ipv4_mapped  # type: ignore[assignment]
    if not addr.is_global or addr.is_multicast:
        raise BlockedDestination(f"blocked non-public address {addr}")


class _GuardedBackend(httpcore.SyncBackend):
    def connect_tcp(self, host: str, port: int, timeout: float | None = None, local_address: str | None = None, socket_options: Iterable | None = None):
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        if not infos:
            raise BlockedDestination(f"cannot resolve {host}")
        for info in infos:
            _check_ip(info[4][0])
        last: Exception | None = None
        for info in infos:
            try:
                return super().connect_tcp(info[4][0], port, timeout, local_address, socket_options)
            except OSError as e:  # try next address
                last = e
            except httpcore.ConnectError as e:
                last = e
        raise httpcore.ConnectError(str(last))


def make_client(timeout: float = 15.0) -> httpx.Client:
    transport = httpx.HTTPTransport(retries=0)
    # httpx doesn't expose network_backend publicly; the pool attribute is
    # stable across httpx 0.2x and covered by tests/test_safefetch.py.
    transport._pool._network_backend = _GuardedBackend()  # type: ignore[attr-defined]
    return httpx.Client(
        transport=transport,
        timeout=httpx.Timeout(timeout, connect=8.0),
        follow_redirects=False,
        headers={"User-Agent": UA, "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.5"},
        trust_env=False,  # never route untrusted fetches via an env proxy
    )


def fetch(client: httpx.Client, url: str, *, accept_prefixes: tuple[str, ...] = ("text/", "application/xhtml", "application/xml", "application/json")) -> tuple[str, str, bytes]:
    """GET with manual, re-validated redirects and a hard size cap.
    Returns (final_url, content_type, body)."""
    for _ in range(MAX_REDIRECTS + 1):
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise BlockedDestination(f"unsupported url {url!r}")
        if parts.port not in (None, 80, 443, 8080, 8443):
            raise BlockedDestination(f"blocked port {parts.port}")
        with client.stream("GET", url) as r:
            if r.is_redirect:
                loc = r.headers.get("location")
                if not loc:
                    raise httpx.HTTPError("redirect without location")
                url = urljoin(url, loc)
                continue
            r.raise_for_status()
            ctype = r.headers.get("content-type", "").split(";")[0].strip().lower()
            if accept_prefixes and not ctype.startswith(accept_prefixes):
                return str(r.url), ctype, b""
            buf = bytearray()
            for chunk in r.iter_bytes():
                buf.extend(chunk)
                if len(buf) > MAX_BYTES:
                    break
            return str(r.url), ctype, bytes(buf[:MAX_BYTES])
    raise httpx.TooManyRedirects(f"more than {MAX_REDIRECTS} redirects")
