"""
HTTP downloads of URLs that come from feeds rather than from our own settings.

Only public addresses are connected to. The check runs on every new connection,
so it covers redirects, and the connection goes to the address that was checked.
Environment proxies and netrc are not used. Bodies are limited in size and time.
"""

import ipaddress
import socket
import time

import requests
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool
from urllib3.exceptions import ConnectTimeoutError, NewConnectionError
from urllib3.util.connection import create_connection

MAX_FEED_BYTES = 100 * 1024 * 1024
MAX_AUDIO_BYTES = 1024 * 1024 * 1024
FEED_DEADLINE = 10 * 60
AUDIO_DEADLINE = 60 * 60

# IPv6 ranges that carry an IPv4 address inside them.
EMBEDDING_NETWORKS = tuple(
    ipaddress.ip_network(n)
    for n in ("::/96", "::ffff:0:0/96", "64:ff9b::/96", "64:ff9b:1::/48", "2002::/16")
)


class DownloadLimitExceeded(requests.RequestException):
    pass


def is_public(address):
    ip = ipaddress.ip_address(address.split("%")[0])
    if ip.version == 6 and any(ip in network for network in EMBEDDING_NETWORKS):
        return False
    return ip.is_global and not ip.is_multicast and not ip.is_reserved


class _PublicOnly:
    """Connection mixin: resolve, check every address, connect to one of them."""

    def _new_conn(self):
        try:
            found = socket.getaddrinfo(
                self._dns_host, self.port, type=socket.SOCK_STREAM
            )
        except (socket.gaierror, UnicodeError) as e:
            raise NewConnectionError(self, f"Could not resolve host: {e}") from e
        addresses = [info[4][0] for info in found]
        if not addresses or not all(is_public(a) for a in addresses):
            raise NewConnectionError(self, "Address is not a public address")
        error = None
        for address in addresses:
            try:
                return create_connection(
                    (address, self.port),
                    self.timeout,
                    source_address=self.source_address,
                    socket_options=self.socket_options,
                )
            except TimeoutError as e:
                error = ConnectTimeoutError(self, f"Connection timed out: {e}")
            except OSError as e:
                error = NewConnectionError(self, f"Failed to connect: {e}")
        raise error


class _HTTPConnection(_PublicOnly, HTTPConnection):
    pass


class _HTTPSConnection(_PublicOnly, HTTPSConnection):
    pass


class _HTTPPool(HTTPConnectionPool):
    ConnectionCls = _HTTPConnection


class _HTTPSPool(HTTPSConnectionPool):
    ConnectionCls = _HTTPSConnection


class _PublicAdapter(HTTPAdapter):
    def init_poolmanager(self, *args, **kwargs):
        super().init_poolmanager(*args, **kwargs)
        self.poolmanager.pool_classes_by_scheme = {
            "http": _HTTPPool,
            "https": _HTTPSPool,
        }


def get(url, **kwargs):
    """Like requests.get, for URLs we did not write ourselves."""
    with requests.Session() as session:
        session.trust_env = False
        session.mount("http://", _PublicAdapter())
        session.mount("https://", _PublicAdapter())
        return session.get(url, **kwargs)


class LimitedReader:
    """File-like wrapper that stops a download past its size or time limit."""

    def __init__(self, raw, max_bytes, deadline_seconds, **read_kwargs):
        self._raw = raw
        self._left = max_bytes
        self._until = time.monotonic() + deadline_seconds
        self._read_kwargs = read_kwargs

    def read(self, amt=None):
        if amt is None or amt < 0:
            return b"".join(iter(lambda: self.read(65536), b""))
        data = self._raw.read(amt, **self._read_kwargs)
        self._left -= len(data)
        if self._left < 0:
            raise DownloadLimitExceeded("Download is larger than the limit")
        if time.monotonic() > self._until:
            raise DownloadLimitExceeded("Download took longer than the limit")
        return data


def fetch_bytes(url, max_bytes=MAX_FEED_BYTES, deadline=FEED_DEADLINE, **kwargs):
    """Download a whole (decoded) body, raising for error statuses."""
    with get(url, stream=True, **kwargs) as resp:
        resp.raise_for_status()
        return LimitedReader(resp.raw, max_bytes, deadline, decode_content=True).read()
