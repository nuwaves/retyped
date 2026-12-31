"""
HTTP downloads of URLs that come from feeds rather than from our own settings.

Only public addresses are connected to. The check runs on every new connection,
so it covers redirects, and the connection goes to the address that was checked.
Environment proxies and netrc are not used. Bodies are limited in size, and the
whole download (connecting, redirects, headers and body) is limited in time.
"""

import contextlib
import ipaddress
import socket
import threading
import time
from contextvars import ContextVar

import requests
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool
from urllib3.exceptions import (
    ConnectTimeoutError,
    DecodeError,
    HTTPError,
    NewConnectionError,
    ProtocolError,
    SSLError,
)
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


class _Deadline:
    """
    Shuts the download's socket down when time is up, which wakes a blocked read.
    A socket timeout can't do this: a server that keeps sending a little never
    trips it. Uses a timer thread, so it works outside the main thread.
    """

    def __init__(self, seconds):
        self._until = time.monotonic() + seconds
        self._lock = threading.Lock()
        self._sock = None
        self._fired = False
        self._timer = threading.Timer(seconds, self._expire)
        self._timer.daemon = True
        self._timer.start()

    @property
    def remaining(self):
        return self._until - time.monotonic()

    @property
    def expired(self):
        return self._fired or self.remaining <= 0

    def check(self):
        if self.expired:
            raise DownloadLimitExceeded("Download took longer than the limit")

    def watch(self, sock):
        with self._lock:
            self._close()
            # A duplicate stays usable after TLS wrapping detaches the original.
            self._sock = sock.dup()
            if self._fired:
                self._shutdown()

    def release(self):
        """Stop holding the current socket, so that closing it really closes it."""
        with self._lock:
            self._close()

    def cancel(self):
        self._timer.cancel()
        self.release()

    def _expire(self):
        with self._lock:
            self._fired = True
            self._shutdown()

    def _shutdown(self):
        if self._sock is not None:
            with contextlib.suppress(OSError):
                self._sock.shutdown(socket.SHUT_RDWR)

    def _close(self):
        if self._sock is not None:
            self._sock.close()
            self._sock = None


# The deadline of the get() in progress in this thread.
_deadline = ContextVar("safe_fetch_deadline")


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
        deadline = _deadline.get()
        for address in addresses:
            deadline.check()
            timeout = deadline.remaining
            if isinstance(self.timeout, (int, float)):
                timeout = min(timeout, self.timeout)
            try:
                sock = create_connection(
                    (address, self.port),
                    timeout,
                    source_address=self.source_address,
                    socket_options=self.socket_options,
                )
                deadline.watch(sock)
                return sock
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

    def build_response(self, req, resp):
        response = super().build_response(req, resp)
        if response.is_redirect:
            # requests would read the whole body into memory before following.
            _deadline.get().release()
            resp.close()
            response._content = b""
            response._content_consumed = True
        return response


def get(url, deadline=AUDIO_DEADLINE, **kwargs):
    """
    Like requests.get, for URLs we did not write ourselves. `deadline` is in
    seconds and also covers reading a streamed body: close the response when done.
    """
    watch = _Deadline(deadline)
    token = _deadline.set(watch)
    try:
        with requests.Session() as session:
            session.trust_env = False
            session.mount("http://", _PublicAdapter())
            session.mount("https://", _PublicAdapter())
            response = session.get(url, **kwargs)
        # Headers cut off by the deadline can still parse as a response.
        watch.check()
    except BaseException as e:
        watch.cancel()
        if isinstance(e, Exception) and watch.expired:
            raise DownloadLimitExceeded("Download took longer than the limit") from e
        raise
    finally:
        _deadline.reset(token)

    close = response.close

    def close_and_cancel():
        try:
            close()
        finally:
            watch.cancel()

    response.close = close_and_cancel
    response.raw.deadline = watch
    return response


# What requests raises for these when it reads a body itself.
_BODY_ERRORS = (
    (ProtocolError, requests.exceptions.ChunkedEncodingError),
    (DecodeError, requests.exceptions.ContentDecodingError),
    (SSLError, requests.exceptions.SSLError),
    (HTTPError, requests.ConnectionError),
)


class LimitedReader:
    """
    File-like wrapper that stops a download past its size or time limit, and
    raises requests exceptions for a body that stalls or breaks off.
    """

    def __init__(self, raw, max_bytes, deadline_seconds, **read_kwargs):
        self._raw = raw
        self._left = max_bytes
        self._until = time.monotonic() + deadline_seconds
        self._read_kwargs = read_kwargs
        deadline = getattr(raw, "deadline", None)
        self._deadline = deadline if isinstance(deadline, _Deadline) else None

    def read(self, amt=None):
        if amt is None or amt < 0:
            return b"".join(iter(lambda: self.read(65536), b""))
        try:
            data = self._raw.read(amt, **self._read_kwargs)
        except HTTPError as e:
            self._check_time()
            error = next(new for old, new in _BODY_ERRORS if isinstance(e, old))
            raise error(e) from e
        self._left -= len(data)
        if self._left < 0:
            raise DownloadLimitExceeded("Download is larger than the limit")
        # A shut-down socket looks like the end of a body of unstated length.
        self._check_time()
        return data

    def _check_time(self):
        if time.monotonic() > self._until or (
            self._deadline and self._deadline.expired
        ):
            raise DownloadLimitExceeded("Download took longer than the limit")


def fetch_bytes(url, max_bytes=MAX_FEED_BYTES, deadline=FEED_DEADLINE, **kwargs):
    """Download a whole (decoded) body, raising for error statuses."""
    with get(url, deadline=deadline, stream=True, **kwargs) as resp:
        resp.raise_for_status()
        return LimitedReader(resp.raw, max_bytes, deadline, decode_content=True).read()
