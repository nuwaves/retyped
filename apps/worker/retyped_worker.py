#!/usr/bin/env python3
"""
Retyped transcription worker: claim an episode, transcribe it on this machine
with Cohere Transcribe 2 Nano (transcribe.cpp), and send the segments back.

It only makes outbound HTTPS requests. Audio URLs come from podcast feeds, so
they are treated as hostile: public addresses only (checked again after every
redirect, and the checked address is the one connected to), bounded size and
length, and ffmpeg limited to plain audio formats on a local file.

Standard library only, plus ffmpeg and the wheels fetch_deps.py installs.
"""

import argparse
import array
import contextlib
import http.client
import ipaddress
import json
import logging
import multiprocessing
import os
import re
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from collections import deque, namedtuple
from concurrent import futures
from concurrent.futures.process import BrokenProcessPool
from urllib.parse import quote, urljoin, urlsplit

log = logging.getLogger("retyped-worker")

USER_AGENT = "RetypedWorker/1.0"
MODEL_NAME = "cohere-transcribe-2.0-nano-Q8_0"
DEFAULT_API = "https://retyped.xyz/api/proxy"

RATE = 16000
MAX_BYTES = 1024**3
MAX_DURATION = 8 * 60 * 60
MIN_FREE_BYTES = 3 * 1024**3
MAX_REDIRECTS = 10
DOWNLOAD_DEADLINE = 60 * 60
CHUNK_MIN_SECONDS = 8
CHUNK_MAX_SECONDS = 20
CHUNK_TIMEOUT = 10 * 60
RENEW_SECONDS = 5 * 60
POLL_SECONDS = 60
AUDIO_FORMATS = "mp3,aac,mov,ogg,wav,flac,matroska"


class DownloadError(Exception):
    pass


class Refused(DownloadError):
    """A URL we will not fetch."""


class AudioError(Exception):
    pass


class Cancelled(Exception):
    pass


class Unreachable(Exception):
    """Retyped can't be reached right now."""


class ApiError(Exception):
    def __init__(self, status):
        super().__init__(f"Retyped answered {status}")
        self.status = status


# Downloading

Target = namedtuple("Target", "host port ip path")

# IPv6 ranges that carry an IPv4 address inside, which could be a private one.
EMBEDDING_NETWORKS = tuple(
    ipaddress.ip_network(n)
    for n in ("::/96", "::ffff:0:0/96", "64:ff9b::/96", "64:ff9b:1::/48", "2002::/16")
)


def is_public(address):
    ip = ipaddress.ip_address(address.split("%")[0])
    if ip.version == 6 and any(ip in network for network in EMBEDDING_NETWORKS):
        return False
    return ip.is_global and not ip.is_multicast and not ip.is_reserved


def check_url(url, resolve=socket.getaddrinfo):
    """Where to connect for url. http is upgraded to https."""
    if not url or any(c <= " " or c == "\x7f" for c in url):
        raise Refused("malformed URL")
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        raise Refused("malformed URL") from None
    if parts.scheme not in ("http", "https"):
        raise Refused("only https URLs are fetched")
    if parts.username is not None or parts.password is not None or not parts.hostname:
        raise Refused("malformed URL")
    if parts.scheme == "http" and port == 80:
        port = None
    port = port or 443
    try:
        found = resolve(parts.hostname, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        raise DownloadError("could not resolve the audio host") from None
    addresses = [info[4][0] for info in found]
    if not addresses or not all(is_public(a) for a in addresses):
        raise Refused("the audio host is not a public address")
    safe = "!#$%&'()*+,-./:;=?@[]_~"
    path = quote(parts.path or "/", safe=safe)
    if parts.query:
        path += "?" + quote(parts.query, safe=safe)
    return Target(parts.hostname, port, addresses[0], path)


class PinnedConnection(http.client.HTTPSConnection):
    """HTTPS to an already checked address, so DNS can't change underneath."""

    def __init__(self, host, port, ip, timeout):
        self.tls = ssl.create_default_context()
        super().__init__(host, port, timeout=timeout, context=self.tls)
        self.ip = ip

    def connect(self):
        sock = socket.create_connection((self.ip, self.port), self.timeout)
        self.sock = self.tls.wrap_socket(sock, server_hostname=self.host)


def download(
    url,
    dest,
    max_bytes,
    resolve=socket.getaddrinfo,
    connect=PinnedConnection,
    cancel=None,
):
    deadline = time.monotonic() + DOWNLOAD_DEADLINE
    for _ in range(MAX_REDIRECTS + 1):
        target = check_url(url, resolve)
        connection = connect(target.host, target.port, target.ip, 60)
        try:
            connection.request(
                "GET",
                target.path,
                headers={"User-Agent": USER_AGENT, "Accept-Encoding": "identity"},
            )
            response = connection.getresponse()
            if response.status in (301, 302, 303, 307, 308):
                location = response.getheader("Location")
                if not location:
                    raise DownloadError("redirect without a location")
                host = f"[{target.host}]" if ":" in target.host else target.host
                url = urljoin(f"https://{host}:{target.port}{target.path}", location)
                continue
            if response.status != 200:
                raise DownloadError(f"audio host answered {response.status}")
            _save(response, dest, max_bytes, deadline, cancel)
            return
        except (OSError, http.client.HTTPException) as e:
            raise DownloadError(f"download failed: {type(e).__name__}") from None
        finally:
            connection.close()
    raise DownloadError("too many redirects")


def _save(response, dest, max_bytes, deadline, cancel):
    try:
        length = int(response.getheader("Content-Length") or 0)
    except ValueError:
        raise DownloadError("bad Content-Length") from None
    if length > max_bytes:
        raise DownloadError("audio is too large")
    total = 0
    with open(dest, "wb") as out:
        while block := response.read(1 << 16):
            total += len(block)
            if total > max_bytes:
                raise DownloadError("audio is too large")
            if time.monotonic() > deadline:
                raise DownloadError("download took too long")
            if cancel is not None and cancel.is_set():
                raise Cancelled()
            out.write(block)
    if not total or total < length:
        raise DownloadError("download was cut short")


# Audio


@contextlib.contextmanager
def decoded(path):
    """A stream of 16 kHz mono float32 samples of the audio file."""
    with tempfile.TemporaryFile() as errors:
        process = subprocess.Popen(
            [
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-protocol_whitelist",
                "file",
                "-format_whitelist",
                AUDIO_FORMATS,
                "-i",
                "file:" + path,
                "-vn",
                "-ac",
                "1",
                "-ar",
                str(RATE),
                "-t",
                str(MAX_DURATION + 1),
                "-f",
                "f32le",
                "pipe:1",
            ],
            stdout=subprocess.PIPE,
            stderr=errors,
        )
        try:
            yield process.stdout
            process.stdout.read()
            if process.wait(60):
                raise AudioError("ffmpeg could not decode the audio")
        finally:
            if process.poll() is None:
                process.kill()
            process.stdout.close()
            process.wait()


def _quietest(samples, low, high):
    """The middle of the quietest tenth of a second between two sample indexes."""
    frame = RATE // 10
    best, cut = None, high
    for start in range(low, high - frame + 1, frame):
        energy = sum(x * x for x in samples[start : start + frame])
        if best is None or energy < best:
            best, cut = energy, start + frame // 2
    return cut


def chunks(stream, min_seconds=CHUNK_MIN_SECONDS, max_seconds=CHUNK_MAX_SECONDS):
    """
    Yield (start, end, samples) pieces of at most max_seconds, cut where it is
    quiet. Holds only one piece in memory.
    """
    low, high = int(min_seconds * RATE), int(max_seconds * RATE)
    held = array.array("f")
    offset = 0
    finished = False
    while True:
        while not finished and len(held) <= high:
            data = stream.read((high + 1 - len(held)) * 4)
            if not data:
                finished = True
            held.frombytes(data[: len(data) - len(data) % 4])
        if not held:
            return
        cut = len(held) if len(held) <= high else _quietest(held, low, high)
        yield offset / RATE, (offset + cut) / RATE, held[:cut]
        offset += cut
        held = held[cut:]
        if offset > MAX_DURATION * RATE:
            raise AudioError("audio is too long")


# The model, one copy per process

_session = None
_keep = []


def _load_model(lib, model_path):
    global _session
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    sys.path.insert(0, lib)
    import transcribe_cpp

    model = transcribe_cpp.Model(model_path, backend="cpu")
    session = model.__enter__().session(n_threads=1)
    _session = session.__enter__()
    _keep.extend([model, session])


def _transcribe_chunk(samples):
    return _session.run(samples, language="en").text


class Engine:
    """Transcribe with several single-threaded processes."""

    def __init__(self, lib, model_path, processes):
        self.args = (lib, model_path)
        self.processes = processes
        self.pool = None

    def transcribe(self, path, cancel):
        if self.pool is None:
            self.pool = futures.ProcessPoolExecutor(
                self.processes,
                mp_context=multiprocessing.get_context("spawn"),
                initializer=_load_model,
                initargs=self.args,
            )
        segments, waiting = [], deque()
        try:
            with decoded(path) as stream:
                for start, end, samples in chunks(stream):
                    if cancel.is_set():
                        raise Cancelled()
                    future = self.pool.submit(_transcribe_chunk, samples)
                    waiting.append((start, end, future))
                    # Don't decode far ahead of the model.
                    while len(waiting) >= 2 * self.processes:
                        self._collect(waiting.popleft(), segments, cancel)
            while waiting:
                self._collect(waiting.popleft(), segments, cancel)
        except (BrokenProcessPool, futures.TimeoutError):
            self.close(kill=True)
            raise AudioError("the model process crashed or hung") from None
        except BaseException:
            for _, _, future in waiting:
                future.cancel()
            raise
        return segments

    def _collect(self, item, segments, cancel):
        start, end, future = item
        deadline = time.monotonic() + CHUNK_TIMEOUT
        while True:
            if cancel.is_set():
                raise Cancelled()
            try:
                text = future.result(timeout=0.5).strip()
                break
            except futures.TimeoutError:
                if time.monotonic() > deadline:
                    raise
        if text:
            segments.append(
                {"start": round(start, 2), "end": round(end, 2), "text": text}
            )

    def close(self, kill=False):
        pool, self.pool = self.pool, None
        if pool is None:
            return
        if kill:
            for process in list((getattr(pool, "_processes", None) or {}).values()):
                process.kill()
        pool.shutdown(wait=not kill, cancel_futures=True)


# Retyped


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow the API elsewhere with the token."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Api:
    def __init__(self, base, token, worker):
        if urlsplit(base).scheme != "https":
            raise SystemExit("The API URL must use https.")
        self.base = base.rstrip("/")
        self.token = token
        self.worker = worker
        self.opener = urllib.request.build_opener(NoRedirect)

    def _post(self, path, body):
        request = urllib.request.Request(
            f"{self.base}/worker/{path}",
            data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json", "User-Agent": USER_AGENT},
            method="POST",
        )
        request.add_unredirected_header("Authorization", f"Bearer {self.token}")
        try:
            with self.opener.open(request, timeout=60) as response:
                text = response.read(1 << 20)
                return response.status, json.loads(text) if text else None
        except urllib.error.HTTPError as e:
            if e.code >= 500 or e.code == 429:
                raise Unreachable(f"Retyped answered {e.code}") from None
            return e.code, None
        except (OSError, ValueError, http.client.HTTPException) as e:
            raise Unreachable(type(e).__name__) from None

    def claim(self):
        status, job = self._post("claim", {"worker": self.worker})
        if status == 204:
            return None
        if status != 200 or not isinstance(job, dict):
            raise ApiError(status)
        return job

    def _job(self, job, action, **body):
        """True if accepted, False if the lease no longer counts."""
        status, _ = self._post(
            f"jobs/{int(job['job_id'])}/{action}",
            {"lease_id": job["lease_id"], **body},
        )
        if status == 409:
            return False
        if status != 200:
            raise ApiError(status)
        return True

    def renew(self, job):
        try:
            return self._job(job, "renew")
        except (Unreachable, ApiError) as e:
            log.warning("Could not renew the lease: %s", e)
            return True

    def submit(self, job, segments, model):
        return self._job(job, "transcript", segments=segments, model=model)

    def fail(self, job, error, release):
        return self._job(job, "failure", error=error, release=release)


# Jobs


def _report(api, job, error, release):
    try:
        api.fail(job, error, release)
    except (Unreachable, ApiError) as e:
        log.warning("Could not report to Retyped (the lease will expire): %s", e)


def run_job(
    api,
    job,
    transcribe,
    cache,
    stop,
    download=download,
    renew_every=RENEW_SECONDS,
):
    """Returns "submitted", "released", "failed" or "lost"."""
    duration = job.get("duration_seconds")
    if duration and duration > MAX_DURATION:
        _report(api, job, "episode is too long for this worker", False)
        return "failed"

    done, cancel, lost = threading.Event(), threading.Event(), threading.Event()

    def keep_lease():
        renewed = time.monotonic()
        while not done.wait(min(renew_every, 0.5)):
            if stop.is_set():
                cancel.set()
            if time.monotonic() - renewed >= renew_every:
                renewed = time.monotonic()
                if not api.renew(job):
                    lost.set()
                    cancel.set()

    keeper = threading.Thread(target=keep_lease, daemon=True)
    keeper.start()
    try:
        try:
            with tempfile.TemporaryDirectory(prefix="job-", dir=cache) as directory:
                path = os.path.join(directory, "audio")
                download(job["audio_url"], path, MAX_BYTES, cancel=cancel)
                segments = transcribe(path, cancel)
            if not segments:
                raise AudioError("no speech found")
        except Exception as e:
            if lost.is_set():
                return "lost"
            if stop.is_set() or isinstance(e, Cancelled):
                _report(api, job, "worker stopping", True)
                return "released"
            # URLs can carry signatures; keep them out of logs and reports.
            error = re.sub(r"https?://\S+", "<url>", f"{type(e).__name__}: {e}")
            log.error("Episode %s failed: %s", job.get("episode_id"), error)
            _report(api, job, error[:1000], False)
            return "failed"
        return _send(api, job, segments, stop)
    finally:
        done.set()
        keeper.join(5)


def _send(api, job, segments, stop):
    # Submitting is idempotent, so retry until Retyped has answered.
    for delay in (0, 10, 30, 60, 120, 300):
        stopping = stop.wait(delay) if delay else False
        try:
            return "submitted" if api.submit(job, segments, MODEL_NAME) else "lost"
        except Unreachable as e:
            log.warning("Could not submit: %s", e)
        except ApiError as e:
            _report(api, job, str(e), False)
            return "failed"
        if stopping:
            break
    _report(api, job, "could not submit", True)
    return "released"


def work(api, engine, cache, stop):
    backoff = POLL_SECONDS
    while not stop.is_set():
        if shutil.disk_usage(cache).free < MIN_FREE_BYTES:
            log.error("Less than %d GB free; waiting", MIN_FREE_BYTES // 1024**3)
            stop.wait(600)
            continue
        try:
            job = api.claim()
        except Unreachable as e:
            backoff = min(backoff * 2, 900)
            log.warning("Retyped unreachable (%s); retrying in %ds", e, backoff)
            stop.wait(backoff)
            continue
        except ApiError as e:
            log.error("%s; check the token and URL. Retrying in 15 minutes", e)
            stop.wait(900)
            continue
        backoff = POLL_SECONDS
        if job is None:
            # Free the model's memory while there is nothing to do.
            engine.close()
            stop.wait(POLL_SECONDS)
            continue
        log.info("Episode %s (%s)", job.get("episode_id"), job.get("kind"))
        started = time.monotonic()
        outcome = run_job(api, job, engine.transcribe, cache, stop)
        log.info(
            "Episode %s %s after %.0f s",
            job.get("episode_id"),
            outcome,
            time.monotonic() - started,
        )
        if outcome == "failed":
            stop.wait(10)


def read_token(path):
    try:
        status = os.stat(path)
        credentials = os.environ.get("CREDENTIALS_DIRECTORY")
        # systemd manages the permissions of its own credential files.
        managed = credentials and os.path.dirname(os.path.abspath(path)) == credentials
        if not managed and (
            status.st_mode & 0o077 or status.st_uid not in (0, os.geteuid())
        ):
            raise SystemExit(f"{path} must be readable by its owner only (chmod 600).")
        with open(path, encoding="ascii") as f:
            token = f.read().strip()
    except (OSError, UnicodeError) as e:
        raise SystemExit(f"Can't read the token file {path}: {type(e).__name__}") from e
    if len(token) < 32:
        raise SystemExit(f"The token in {path} is shorter than 32 characters.")
    return token


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--self-test",
        metavar="AUDIO_FILE",
        help="transcribe a local file, print the segments and exit (no network)",
    )
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    home = os.environ.get("RETYPED_WORKER_HOME") or os.path.dirname(
        os.path.abspath(__file__)
    )
    lib, model = os.path.join(home, "lib"), os.path.join(home, "model.gguf")
    if not shutil.which("ffmpeg"):
        raise SystemExit("ffmpeg is not installed.")
    if not os.path.isdir(lib) or not os.path.isfile(model):
        raise SystemExit(f"Run fetch_deps.py first: no lib/ or model.gguf in {home}.")
    processes = int(os.environ.get("RETYPED_WORKER_PROCESSES") or 4)
    engine = Engine(lib, model, processes)

    if args.self_test:
        started = time.monotonic()
        segments = engine.transcribe(os.path.abspath(args.self_test), threading.Event())
        engine.close()
        for segment in segments:
            print(f"{segment['start']:8.2f} {segment['end']:8.2f} {segment['text']}")
        print(f"{len(segments)} segments in {time.monotonic() - started:.1f} s")
        return

    token_file = os.environ.get("RETYPED_WORKER_TOKEN_FILE") or os.path.join(
        os.environ.get("CREDENTIALS_DIRECTORY") or "/etc/retyped-worker", "token"
    )
    api = Api(
        os.environ.get("RETYPED_API_URL") or DEFAULT_API,
        read_token(token_file),
        os.environ.get("RETYPED_WORKER_NAME") or socket.gethostname(),
    )
    cache = os.environ.get("RETYPED_WORKER_CACHE") or "/var/cache/retyped-worker"
    os.makedirs(cache, exist_ok=True)
    # Left behind by a crash or power cut.
    for name in os.listdir(cache):
        if name.startswith("job-"):
            shutil.rmtree(os.path.join(cache, name), ignore_errors=True)

    stop = threading.Event()
    for number in (signal.SIGTERM, signal.SIGINT):
        signal.signal(number, lambda *_: stop.set())
    with contextlib.suppress(OSError):
        os.nice(10)
    try:
        work(api, engine, cache, stop)
    finally:
        engine.close(kill=True)


if __name__ == "__main__":
    main()
