#!/usr/bin/env python3
"""
Retyped transcription worker: claim an episode, transcribe it on this machine
with Cohere Transcribe 2 Nano (transcribe.cpp), and send the segments back.

It only makes outbound HTTPS requests. Audio URLs come from podcast feeds, so
they are treated as hostile: public addresses only (checked again after every
redirect, and the checked address is the one connected to), bounded size and
length, and ffmpeg limited to plain audio formats on a local file.

A finished transcript is kept in the state directory until Retyped has given a
verdict, and a worker that keeps failing stops claiming until it passes its own
self-test.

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
import wave
from collections import Counter, deque, namedtuple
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
# The server's lease, if a claim doesn't say. The diarizer is stopped once this
# share of it has passed without a successful renewal.
LEASE_SECONDS = 30 * 60
LEASE_SHARE = 0.9
POLL_SECONDS = 60
AUDIO_FORMATS = "mp3,aac,mov,ogg,wav,flac,matroska"
FFMPEG_LIMIT = 4 * 60 * 60
# Failures in a row that may be ours before we stop claiming.
BREAKER_FAILURES = 3
# Failures of one episode, with the self-test passing, before we blame it.
EPISODE_FAILURES = 4
BREAKER_SECONDS = 5 * 60
BREAKER_MAX_SECONDS = 60 * 60
# Finished transcripts waiting for Retyped. The size is the server's body limit.
MAX_SAVED = 20
MAX_SAVED_BYTES = 2_000_000
MAX_SAVED_AGE = 7 * 24 * 60 * 60
# Speaker diarization, when configured. Memory grows with the length of the
# audio (about 1.7 GB for 97 minutes), so long episodes are left unlabelled.
# How long it may run: a share of the audio's length (under load a Pi 5 managed
# only about twice real time), and never less than the floor.
DIARIZE_MIN_TIMEOUT = 20 * 60
DIARIZE_TIMEOUT_PER_SECOND = 0.75
DIARIZE_MAX_SECONDS = 3 * 60 * 60
MAX_DIARIZER_OUTPUT = 5_000_000
# The same limit as the server's.
MAX_SPEAKERS = 20
# Shorter turns are interjections; they stay with the speaker around them.
MIN_TURN_SECONDS = 1.5
# How far a turn boundary may move to be cut in a pause. A move never leaves the
# turn on either side shorter than MIN_TURN_SECONDS, and never shortens one that
# is already shorter.
TURN_SNAP_SECONDS = 1.0


class DownloadError(Exception):
    pass


class Refused(DownloadError):
    """A URL we will not fetch."""


class NetworkError(DownloadError):
    """The connection failed. One host's fault, or our own network's."""


class AudioError(Exception):
    pass


class NoSpeech(AudioError):
    pass


class ModelError(Exception):
    pass


class WorkerFault(Exception):
    """This machine's fault, whatever the episode."""


class Cancelled(Exception):
    pass


class Unreachable(Exception):
    """Retyped can't be reached right now."""


class ServerError(Unreachable):
    """Retyped, or the proxy in front of it, answered with a 5xx."""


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
        raise NetworkError("could not resolve the audio host") from None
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
        self.guard = None

    def connect(self):
        family = socket.AF_INET6 if ":" in self.ip else socket.AF_INET
        sock = socket.socket(family, socket.SOCK_STREAM)
        try:
            sock.settimeout(self.timeout)
            # A second handle on the socket, so abort() reaches it at any stage:
            # connecting, handshaking or reading.
            self.guard = sock.dup()
            sock.connect((self.ip, self.port))
            self.sock = self.wrap(sock)
        except BaseException:
            sock.close()
            raise

    def wrap(self, sock):
        tls = self.tls.wrap_socket(
            sock, server_hostname=self.host, do_handshake_on_connect=False
        )
        tls.do_handshake()
        return tls

    def abort(self):
        """Wake whoever is blocked on the socket. Safe from another thread."""
        if self.guard is not None:
            with contextlib.suppress(OSError):
                self.guard.shutdown(socket.SHUT_RDWR)

    def release(self):
        if self.guard is not None:
            self.guard.close()


def _stopped(deadline, cancel):
    """Why a download has to stop now, if it does."""
    if cancel is not None and cancel.is_set():
        return Cancelled()
    if time.monotonic() > deadline:
        return DownloadError("download took too long")
    return None


@contextlib.contextmanager
def _guarded(connection, deadline, cancel):
    """
    Cut the connection at the deadline or on cancel. A socket timeout alone
    lets a host that drips a byte at a time hold one read forever.
    """
    done = threading.Event()
    abort = getattr(connection, "abort", lambda: None)

    def watch():
        while not done.wait(0.1):
            if _stopped(deadline, cancel):
                abort()

    watcher = threading.Thread(target=watch, daemon=True)
    watcher.start()
    try:
        try:
            yield
        except Exception as e:
            raise (_stopped(deadline, cancel) or e) from None
        # A cut connection can look like the end of the file.
        if reason := _stopped(deadline, cancel):
            raise reason
    finally:
        done.set()
        watcher.join()
        connection.close()
        getattr(connection, "release", lambda: None)()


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
        with _guarded(connection, deadline, cancel):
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
                    url = urljoin(
                        f"https://{host}:{target.port}{target.path}", location
                    )
                    continue
                if response.status != 200:
                    raise DownloadError(f"audio host answered {response.status}")
                _save(response, dest, max_bytes, deadline, cancel)
            except (OSError, http.client.HTTPException) as e:
                raise NetworkError(f"download failed: {type(e).__name__}") from None
        return
    raise DownloadError("too many redirects")


def _save(response, dest, max_bytes, deadline, cancel):
    try:
        length = int(response.getheader("Content-Length") or 0)
    except ValueError:
        raise DownloadError("bad Content-Length") from None
    if length > max_bytes:
        raise DownloadError("audio is too large")
    total = 0
    try:
        with open(dest, "wb") as out:
            while block := _read(response):
                total += len(block)
                if total > max_bytes:
                    raise DownloadError("audio is too large")
                if reason := _stopped(deadline, cancel):
                    raise reason
                out.write(block)
    except OSError as e:
        raise WorkerFault(f"could not write the audio: {type(e).__name__}") from None
    if not total or total < length:
        raise NetworkError("download was cut short")


def _read(response):
    try:
        # read1 returns what has arrived; read would wait to fill the block.
        return response.read1(1 << 16)
    except (OSError, http.client.HTTPException) as e:
        raise NetworkError(f"download failed: {type(e).__name__}") from None


# Audio


@contextlib.contextmanager
def decoded(path, cancel=None, to=None, seconds=MAX_DURATION + 1):
    """A stream of 16 kHz mono float32 samples of the audio file."""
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
            str(seconds),
            *(
                ["-f", "wav", "-c:a", "pcm_s16le", to]
                if to
                else ["-f", "f32le", "pipe:1"]
            ),
        ],
        stdout=subprocess.PIPE,
        # A hostile file can make it print without end.
        stderr=subprocess.DEVNULL,
    )
    done, killed = threading.Event(), []

    def watch():
        # It may hang without writing anything, so nothing reading the stream
        # would ever get to check.
        deadline = time.monotonic() + FFMPEG_LIMIT
        while not done.wait(0.1):
            if cancel is not None and cancel.is_set():
                killed.append(Cancelled())
            elif time.monotonic() > deadline:
                killed.append(AudioError("decoding took too long"))
            else:
                continue
            process.kill()
            return

    watcher = threading.Thread(target=watch, daemon=True)
    watcher.start()
    try:
        try:
            yield process.stdout
            process.stdout.read()
            failed = process.wait(60)
        except Exception as e:
            raise (killed[0] if killed else e) from None
        # A killed decoder's output ends early; never take it for the whole file.
        if killed:
            raise killed[0]
        if failed:
            raise AudioError("ffmpeg could not decode the audio")
    finally:
        done.set()
        watcher.join()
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


def _nearby_pause(samples, cut, low, high):
    """
    cut, moved to the middle of a quieter tenth of a second within
    TURN_SNAP_SECONDS of it, from low to high. Ties go to the closest.
    """
    frame = RATE // 10
    half = frame // 2
    reach = int(TURN_SNAP_SECONDS * RATE) // frame
    if cut + half > len(samples):
        return cut
    best = None
    for step in range(-reach, reach + 1):
        middle = cut + step * frame
        if middle < max(low, half) or middle > high or middle + half > len(samples):
            continue
        energy = sum(x * x for x in samples[middle - half : middle + half])
        key = (energy, abs(step))
        if best is None or key < best[0]:
            best = (key, middle)
    return cut if best is None else best[1]


def chunks(
    stream, min_seconds=CHUNK_MIN_SECONDS, max_seconds=CHUNK_MAX_SECONDS, turns=None
):
    """
    Yield (start, end, samples) pieces of at most max_seconds, cut where it is
    quiet. Holds only one piece in memory.

    With turns, [(start_seconds, speaker), ...] from speaker_turns, a piece
    never spans two turns and each yield ends with its speaker. The diarizer's
    turn boundaries are moved into a nearby pause where there is one.
    """
    low, high = int(min_seconds * RATE), int(max_seconds * RATE)
    shortest = int(MIN_TURN_SECONDS * RATE)
    held = array.array("f")
    offset = 0
    finished = False
    speaker = turns[0][1] if turns else None
    ahead = deque((int(start * RATE), who) for start, who in (turns or [])[1:])
    while True:
        while not finished and len(held) <= high:
            data = stream.read((high + 1 - len(held)) * 4)
            if not data:
                finished = True
            held.frombytes(data[: len(data) - len(data) % 4])
        if not held:
            return
        while ahead and ahead[0][0] <= offset:
            speaker = ahead.popleft()[1]
        left = ahead[0][0] - offset if ahead else None
        turned = left is not None and left <= min(len(held), high)
        if turned:
            # Where the turn after this boundary stops, as far as is known.
            after = len(held)
            if len(ahead) > 1:
                after = min(after, ahead[1][0] - offset)
            end = min(high, after - min(shortest, after - left))
            cut = _nearby_pause(held, left, min(shortest, left), end)
        elif len(held) <= high:
            cut = len(held)
        else:
            # Don't leave a sliver between a cap and the next turn.
            limit = high if left is None else min(high, left - low)
            cut = _quietest(held, low, limit)
        piece = (offset / RATE, (offset + cut) / RATE, held[:cut])
        yield piece if turns is None else (*piece, speaker)
        if turned:
            # The cut may be a little before the boundary it stands for.
            speaker = ahead.popleft()[1]
        offset += cut
        held = held[cut:]
        if offset > MAX_DURATION * RATE:
            raise AudioError("audio is too long")


# Who is speaking


def parse_diarization(output):
    """The diarizer's JSON as checked segments. ValueError if it isn't."""
    try:
        data = json.loads(output)
    except RecursionError:
        raise ValueError("diarizer output is nested too deep") from None
    segments = data.get("segments") if isinstance(data, dict) else None
    if not isinstance(segments, list) or not segments:
        raise ValueError("diarizer found no segments")
    for item in segments:
        if not isinstance(item, dict):
            raise ValueError("bad diarizer segment")
        start, end, speaker = (item.get(k) for k in ("start", "end", "speaker"))
        # The comparisons also reject NaN and infinity.
        if (
            type(start) not in (int, float)
            or type(end) not in (int, float)
            or type(speaker) is not int
            or not 0 <= start <= end <= MAX_DURATION + 1
            or not 1 <= speaker <= MAX_SPEAKERS
        ):
            raise ValueError("bad diarizer segment")
    return segments


def speaker_turns(segments):
    """
    Turn a diarizer's segments, which overlap and leave gaps, into
    [(start_seconds, speaker), ...]. Each turn lasts until the next one, the
    first starts at 0 and the last runs to the end, so no audio is left out.
    """
    turns, end = [], 0.0
    for item in sorted(segments, key=lambda s: (s["start"], -s["end"])):
        if not turns:
            turns.append((0.0, item["speaker"]))
            end = item["end"]
        elif item["speaker"] == turns[-1][1]:
            end = max(end, item["end"])
        # Someone speaking entirely over another's turn doesn't take it.
        elif item["end"] > end:
            turns.append(((item["start"] + end) / 2, item["speaker"]))
            end = item["end"]
    merged = []
    for number, (start, speaker) in enumerate(turns):
        stop = turns[number + 1][0] if number + 1 < len(turns) else end
        if merged and (stop - start < MIN_TURN_SECONDS or merged[-1][1] == speaker):
            continue
        merged.append((start, speaker))
    if len(merged) > 1 and merged[1][0] < MIN_TURN_SECONDS:
        merged = [(0.0, merged[1][1]), *merged[2:]]
    return merged


class Diarizer:
    """NeMo-Speech.cpp's diarizer in offline mode, run as a separate command."""

    def __init__(self, command, model, timeout=None, max_seconds=DIARIZE_MAX_SECONDS):
        self.command = command
        self.model = model
        self.timeout = timeout
        self.max_seconds = max_seconds

    def time_limit(self, seconds):
        """How long the diarizer may run on this much audio; timeout overrides."""
        if self.timeout is not None:
            return self.timeout
        return max(DIARIZE_MIN_TIMEOUT, DIARIZE_TIMEOUT_PER_SECOND * seconds)

    def turns(self, path, cancel, expired=None):
        """
        Speaker turns for the audio at path, or None if they can't be had:
        the transcript matters more than its labels.
        """
        wav = f"{path}.diarize.wav"
        output = f"{path}.diarize.json"
        try:
            with decoded(path, cancel, to=wav, seconds=self.max_seconds + 1):
                pass
            # 16-bit mono behind a header of well under a second.
            if os.path.getsize(wav) > (self.max_seconds + 0.5) * RATE * 2:
                raise ValueError("audio is too long to diarize")
            seconds = os.path.getsize(wav) / (RATE * 2)
            self._run(wav, output, cancel, self.time_limit(seconds), expired)
            with open(output, "rb") as f:
                return speaker_turns(parse_diarization(f.read(MAX_DIARIZER_OUTPUT)))
        except Cancelled:
            raise
        except Exception as e:
            log.warning(
                "Diarization failed, transcribing without speakers: %s: %s",
                type(e).__name__,
                e,
            )
            return None
        finally:
            for name in (wav, output):
                with contextlib.suppress(OSError):
                    os.remove(name)

    def _run(self, wav, output, cancel, limit=None, expired=None):
        """expired: set once the lease may have lapsed."""
        command = [self.command, "diarize", wav, "--model", self.model]
        # Not --offline, which refuses audio over about six minutes.
        command += ["--preset", "v3-offline", "--format", "json"]
        with open(output, "wb") as out:
            process = subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=subprocess.DEVNULL,
            )
            try:
                # If memory runs out, lose this process rather than the worker.
                with (
                    contextlib.suppress(OSError),
                    open(f"/proc/{process.pid}/oom_score_adj", "w") as f,
                ):
                    f.write("1000")
                if limit is None:
                    limit = self.time_limit(os.path.getsize(wav) / (RATE * 2))
                deadline = time.monotonic() + limit
                while process.poll() is None:
                    if cancel.wait(0.2):
                        raise Cancelled()
                    if time.monotonic() > deadline:
                        raise TimeoutError("the diarizer took too long")
                    if expired is not None and expired.is_set():
                        raise TimeoutError("the lease could not be renewed")
                    if os.path.getsize(output) > MAX_DIARIZER_OUTPUT:
                        raise ValueError("the diarizer printed too much")
            finally:
                if process.poll() is None:
                    process.kill()
                process.wait()
        if process.returncode:
            raise ValueError(f"the diarizer exited with {process.returncode}")


def configured_diarizer(env):
    """The diarizer the environment names, or None."""
    command = env.get("RETYPED_WORKER_DIARIZER")
    model = env.get("RETYPED_WORKER_DIARIZER_MODEL")
    if not command or not model:
        return None
    limits = {}
    for option, name in (
        ("timeout", "RETYPED_WORKER_DIARIZE_TIMEOUT"),
        ("max_seconds", "RETYPED_WORKER_DIARIZE_MAX_SECONDS"),
    ):
        try:
            if env.get(name):
                limits[option] = int(env[name])
        except ValueError:
            log.warning("Ignoring %s: not a whole number", name)
    return Diarizer(command, model, **limits)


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

    def __init__(self, lib, model_path, processes, diarizer=None):
        self.args = (lib, model_path)
        self.diarizer = diarizer
        self.processes = processes
        self.pool = None

    def transcribe(self, path, cancel, diarize=False, expired=None):
        turns = None
        if diarize and self.diarizer is not None:
            turns = self.diarizer.turns(path, cancel, expired)
        if self.pool is None:
            self.pool = futures.ProcessPoolExecutor(
                self.processes,
                mp_context=multiprocessing.get_context("spawn"),
                initializer=_load_model,
                initargs=self.args,
            )
        segments, waiting = [], deque()
        try:
            with decoded(path, cancel) as stream:
                for start, end, samples, *speaker in chunks(stream, turns=turns):
                    if cancel.is_set():
                        raise Cancelled()
                    future = self.pool.submit(_transcribe_chunk, samples)
                    waiting.append((start, end, future, speaker))
                    # Don't decode far ahead of the model.
                    while len(waiting) >= 2 * self.processes:
                        self._collect(waiting.popleft(), segments, cancel)
            while waiting:
                self._collect(waiting.popleft(), segments, cancel)
        except (BrokenProcessPool, futures.TimeoutError):
            self.close(kill=True)
            raise ModelError("the model process crashed or hung") from None
        except BaseException:
            for _, _, future, _ in waiting:
                future.cancel()
            raise
        return segments

    def _collect(self, item, segments, cancel):
        start, end, future, speaker = item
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
            segment = {"start": round(start, 2), "end": round(end, 2), "text": text}
            if speaker:
                segment["speaker"] = speaker[0]
            segments.append(segment)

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
            if e.code >= 500:
                raise ServerError(f"Retyped answered {e.code}") from None
            if e.code == 429:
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
        """True or False as Retyped answers, None if it couldn't be asked."""
        try:
            return self._job(job, "renew")
        except (Unreachable, ApiError) as e:
            log.warning("Could not renew the lease: %s", e)
            return None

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


def _report_network_failure(api, job, error, stop):
    """
    A download failed on the network, and the report shows whose. If Retyped
    gets it, our network works: the audio host's fault, using an attempt. If
    Retyped can't be reached either, release the job (no attempt) instead, and
    keep trying until that gets through, claiming nothing meanwhile.
    """
    release, delay = False, POLL_SECONDS
    while True:
        try:
            api.fail(job, error, release)
        except (ServerError, ApiError) as e:
            log.warning("Could not report to Retyped (the lease will expire): %s", e)
        except Unreachable as e:
            release = True
            log.warning("Retyped unreachable too (%s); retrying in %ds", e, delay)
            if not stop.wait(delay):
                delay = min(delay * 2, 900)
                continue
        return "released" if release else "failed"


class Outbox:
    """Finished transcripts on disk, until Retyped has given a verdict."""

    def __init__(self, directory):
        self.directory = directory
        os.makedirs(directory, mode=0o700, exist_ok=True)

    def _path(self, job_id):
        return os.path.join(self.directory, f"{int(job_id)}.json")

    def save(self, job, segments):
        """True once the transcript would survive a crash or power cut."""
        kept = {key: job.get(key) for key in ("job_id", "lease_id", "episode_id")}
        data = json.dumps(
            {"job": kept, "segments": segments, "saved_at": time.time()}
        ).encode("utf-8")
        if len(data) > MAX_SAVED_BYTES:
            log.error("Transcript too large to keep (%d bytes)", len(data))
            return False
        try:
            path = self._path(job["job_id"])
            flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
            with os.fdopen(os.open(path + ".tmp", flags, 0o600), "wb") as out:
                out.write(data)
                out.flush()
                os.fsync(out.fileno())
            os.replace(path + ".tmp", path)
            directory = os.open(self.directory, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        except OSError as e:
            log.error("Could not keep the transcript: %s", e)
            return False
        for item in self.items()[:-MAX_SAVED]:
            log.error("Too many unsent transcripts; dropping the oldest")
            self.remove(item["job"]["job_id"])
        return True

    def items(self):
        """Oldest first. Drops half-written, unreadable and expired files."""
        found = []
        for name in os.listdir(self.directory):
            if not re.fullmatch(r"\d+\.json(\.tmp)?", name):
                continue
            path = os.path.join(self.directory, name)
            try:
                with open(path, "rb") as f:
                    item = json.loads(f.read(MAX_SAVED_BYTES + 1))
                int(item["job"]["job_id"])
                fresh = time.time() - item["saved_at"] <= MAX_SAVED_AGE
                if name.endswith(".json") and item["segments"] and fresh:
                    found.append(item)
                    continue
            except (OSError, ValueError, KeyError, TypeError):
                pass
            log.warning("Dropping unsent file %s", name)
            with contextlib.suppress(OSError):
                os.remove(path)
        return sorted(found, key=lambda item: item["saved_at"])

    def remove(self, job_id):
        with contextlib.suppress(OSError):
            os.remove(self._path(job_id))


class Health:
    """Tells a broken worker from bad audio."""

    def __init__(self, self_test=None):
        self.self_test = self_test
        self.failures = Counter()
        self.streak = 0
        self.hosts = set()
        self.tripped = False
        self.pause = BREAKER_SECONDS

    def succeeded(self):
        self.streak = 0
        self.hosts.clear()
        self.pause = BREAKER_SECONDS

    def judge(self, job, error):
        """
        True to release the job without using an attempt (the fault is, or may
        be, ours); False to report it as the episode's failure. A NetworkError
        is always False here: _report_network_failure decides on evidence.
        """
        if isinstance(error, WorkerFault):
            self.tripped = True
            return True
        if isinstance(error, NetworkError):
            # Several hosts in a row may be a fault of ours that Retyped can't
            # show (DNS, routing): slow down, so it uses up attempts slowly.
            self.hosts.add(urlsplit(job.get("audio_url", "")).hostname)
            if len(self.hosts) >= BREAKER_FAILURES:
                self.tripped = True
            return False
        # Anything else means the download itself got through.
        self.hosts.clear()
        if isinstance(error, DownloadError) or self.self_test is None:
            return False
        if not self.self_test():
            self.tripped = True
            return True
        if isinstance(error, AudioError) and not isinstance(error, NoSpeech):
            return False
        # The self-test passes, but this kind of failure could still be ours.
        episode = job.get("episode_id")
        self.failures[episode] += 1
        self.streak += 1
        if self.failures[episode] >= EPISODE_FAILURES:
            del self.failures[episode]
            return False
        if self.streak >= BREAKER_FAILURES:
            self.tripped = True
        return True


def self_test(engine, cache):
    """Whether decoding and the model still work, on two seconds of tone."""
    path = os.path.join(cache, "self-test.wav")
    try:
        tone = array.array("h", ([8000] * 20 + [-8000] * 20) * (2 * RATE // 40))
        with wave.open(path, "wb") as out:
            out.setnchannels(1)
            out.setsampwidth(2)
            out.setframerate(RATE)
            out.writeframes(tone.tobytes())
        engine.transcribe(path, threading.Event())
        return True
    except Exception as e:
        log.error("Self-test failed: %s: %s", type(e).__name__, e)
        return False


def _fetch(*args, **kwargs):
    download(*args, **kwargs)


def run_job(
    api,
    job,
    transcribe,
    cache,
    stop,
    download=_fetch,
    renew_every=RENEW_SECONDS,
    outbox=None,
    health=None,
    segments=None,
):
    """
    Returns "submitted", "saved" (to send later), "released", "failed" or
    "lost". segments: an already finished transcript of this episode.
    """
    health = health or Health()
    duration = job.get("duration_seconds")
    if segments is None and duration and duration > MAX_DURATION:
        _report(api, job, "episode is too long for this worker", False)
        return "failed"

    done, cancel, lost = threading.Event(), threading.Event(), threading.Event()
    expired = threading.Event()
    lease = job.get("lease_seconds") or LEASE_SECONDS

    def keep_lease():
        renewed = confirmed = time.monotonic()
        while not done.wait(min(renew_every, 0.5)):
            if stop.is_set():
                cancel.set()
            if time.monotonic() - renewed >= renew_every:
                renewed = time.monotonic()
                answer = api.renew(job)
                if answer:
                    confirmed = renewed
                    expired.clear()
                elif answer is not None:
                    lost.set()
                    cancel.set()
            if time.monotonic() - confirmed >= lease * LEASE_SHARE:
                expired.set()

    keeper = threading.Thread(target=keep_lease, daemon=True)
    keeper.start()
    try:
        try:
            if segments is None:
                with tempfile.TemporaryDirectory(prefix="job-", dir=cache) as directory:
                    path = os.path.join(directory, "audio")
                    download(job["audio_url"], path, MAX_BYTES, cancel=cancel)
                    # The server asks for speaker labels job by job.
                    asked = job.get("diarize") is True
                    options = {"diarize": True, "expired": expired} if asked else {}
                    segments = transcribe(path, cancel, **options)
                if not segments:
                    raise NoSpeech("no speech found")
                health.succeeded()
        except Exception as e:
            if lost.is_set():
                return "lost"
            if stop.is_set() or isinstance(e, Cancelled):
                _report(api, job, "worker stopping", True)
                return "released"
            # URLs can carry signatures; keep them out of logs and reports.
            error = re.sub(r"https?://\S+", "<url>", f"{type(e).__name__}: {e}")
            log.error("Episode %s failed: %s", job.get("episode_id"), error)
            release = health.judge(job, e)
            if isinstance(e, NetworkError):
                return _report_network_failure(api, job, error[:1000], stop)
            _report(api, job, error[:1000], release)
            return "released" if release else "failed"
        # Saved before the first try, so a crash or power cut can't lose it.
        if outbox is not None and not outbox.save(job, segments):
            outbox = None
        return _send(api, job, segments, stop, outbox)
    finally:
        done.set()
        keeper.join(5)


def _deliver(api, job, segments, outbox):
    """
    One try at submitting. Returns "submitted", "lost" or "failed" (final),
    "kept" (refused for now), "error" (a 5xx) or None (unreachable).
    """
    try:
        accepted = api.submit(job, segments, MODEL_NAME)
        outcome = "submitted" if accepted else "lost"
    except ServerError as e:
        log.warning("Could not submit: %s", e)
        return "error"
    except Unreachable as e:
        log.warning("Could not submit: %s", e)
        return None
    except ApiError as e:
        # A bad token or URL says nothing about the transcript.
        if outbox is not None and e.status not in (400, 413):
            log.error("Could not submit, keeping the transcript: %s", e)
            return "kept"
        _report(api, job, str(e), False)
        outcome = "failed"
    if outbox is not None:
        outbox.remove(job["job_id"])
    return outcome


def _send(api, job, segments, stop, outbox=None):
    # Submitting is idempotent, so retry until Retyped has answered.
    for delay in (0, 10, 30, 60, 120, 300):
        stopping = stop.wait(delay) if delay else False
        outcome = _deliver(api, job, segments, outbox)
        if outcome == "kept":
            return "saved"
        if outcome and outcome != "error":
            return outcome
        if stopping:
            break
    if outbox is not None:
        # Not released: releasing would give up the lease we submit under.
        return "saved"
    _report(api, job, "could not submit", True)
    return "released"


def flush(api, outbox):
    """Send what earlier jobs, or an earlier run, could not."""
    for item in outbox.items():
        outcome = _deliver(api, item["job"], item["segments"], outbox)
        if outcome is None:
            return
        log.info("Saved episode %s: %s", item["job"].get("episode_id"), outcome)


def work(api, engine, cache, stop, outbox=None):
    backoff = POLL_SECONDS
    health = Health(lambda: self_test(engine, cache))
    while not stop.is_set():
        if outbox is not None:
            flush(api, outbox)
        if health.tripped:
            engine.close(kill=True)
            log.error(
                "This worker looks broken; not claiming for %d s, then testing",
                health.pause,
            )
            stop.wait(health.pause)
            health.pause = min(health.pause * 2, BREAKER_MAX_SECONDS)
            if not stop.is_set() and health.self_test():
                log.info("Self-test passed; claiming again")
                health.tripped = False
            continue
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
        # Claimed again before its saved transcript got through: send that one.
        saved = next(
            (
                item
                for item in (outbox.items() if outbox is not None else [])
                if item["job"].get("episode_id") == job.get("episode_id")
            ),
            None,
        )
        outcome = run_job(
            api,
            job,
            engine.transcribe,
            cache,
            stop,
            outbox=outbox,
            health=health,
            segments=saved and saved["segments"],
        )
        if saved and saved["job"]["job_id"] != job["job_id"]:
            outbox.remove(saved["job"]["job_id"])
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
    engine = Engine(lib, model, processes, configured_diarizer(os.environ))

    if args.self_test:
        started = time.monotonic()
        # A copy, so the diarizer's temporary files don't go next to the original.
        with tempfile.TemporaryDirectory() as directory:
            path = shutil.copy(args.self_test, os.path.join(directory, "audio"))
            segments = engine.transcribe(path, threading.Event(), diarize=True)
        engine.close()
        for segment in segments:
            who = f"[{segment['speaker']}] " if "speaker" in segment else ""
            print(
                f"{segment['start']:8.2f} {segment['end']:8.2f} {who}{segment['text']}"
            )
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

    state = os.environ.get("RETYPED_WORKER_STATE") or os.environ.get("STATE_DIRECTORY")
    outbox = Outbox(state or "/var/lib/retyped-worker")

    stop = threading.Event()
    for number in (signal.SIGTERM, signal.SIGINT):
        signal.signal(number, lambda *_: stop.set())
    with contextlib.suppress(OSError):
        os.nice(10)
    try:
        work(api, engine, cache, stop, outbox)
    finally:
        engine.close(kill=True)


if __name__ == "__main__":
    main()
