"""
Contract for the mt1 transcription worker.

Requires
- Python 3.11+, ffmpeg; the model is injected, so these tests need neither the
  model nor a network.

Ensures
- Audio is fetched over https only (http is upgraded), and only from public
  addresses, on the first request and after every redirect, connecting to the
  address that was checked.
- Downloads are capped in size and truncated ones are refused.
- Audio is cut into contiguous chunks no longer than the limit, at quiet spots.
- On stop, or a lost lease, the job is released or dropped; failures are reported.
- A slow host can't outlast the download deadline or a cancel, at any stage.
- ffmpeg is killed on cancel or at its time limit, even when it says nothing.
- A broken worker stops claiming, without using up episodes' attempts, until
  its self-test passes again.
- A finished transcript is kept on disk until Retyped gives a verdict.

Invariants
- The API token is only sent to the API over https, never to audio hosts,
  and is read only from a private file.
- Temporary files are gone after every job.
"""

import array
import io
import itertools
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import wave
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import retyped_worker as w

PUBLIC = "93.184.216.34"


def resolver(table):
    def resolve(host, port, *args, **kwargs):
        addresses = table.get(host, host)
        if isinstance(addresses, str):
            addresses = [addresses]
        return [(2, 1, 6, "", (address, port)) for address in addresses]

    return resolve


class FakeResponse:
    def __init__(self, status=200, body=b"", headers=None):
        self.status = status
        self.headers = headers or {}
        self._body = io.BytesIO(body)

    def getheader(self, name, default=None):
        return self.headers.get(name, default)

    def read(self, size=-1):
        return self._body.read(size)

    read1 = read


class FakeNet:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.requests = []

    def __call__(self, host, port, ip, timeout):
        net = self

        class Connection:
            def request(self, method, path, headers=None):
                net.requests.append((host, port, ip, path, headers or {}))

            def getresponse(self):
                return net.responses.pop(0)

            def close(self):
                pass

        return Connection()


class UrlTest(unittest.TestCase):
    def test_private_and_special_addresses_are_refused(self):
        for address in (
            "127.0.0.1",
            "10.0.0.5",
            "172.16.0.1",
            "192.168.1.1",
            "169.254.169.254",
            "100.64.0.1",
            "0.0.0.0",
            "224.0.0.1",
            "255.255.255.255",
            "::1",
            "::",
            "fe80::1",
            "fc00::1",
            "ff02::1",
            "::ffff:127.0.0.1",
            "::ffff:10.0.0.1",
            "64:ff9b::a00:1",
            "2002:a00:1::",
        ):
            with self.subTest(address), self.assertRaises(w.Refused):
                w.check_url("https://h.example/a", resolver({"h.example": address}))

    def test_one_private_address_among_public_ones_is_enough(self):
        with self.assertRaises(w.Refused):
            w.check_url(
                "https://h.example/a",
                resolver({"h.example": [PUBLIC, "127.0.0.1"]}),
            )

    def test_schemes_and_userinfo(self):
        resolve = resolver({"h.example": PUBLIC})
        for url in (
            "file:///etc/passwd",
            "ftp://h.example/a",
            "https://user:pw@h.example/a",
            "https:///a",
            "https://h.example:bad/a",
            "https://h.example/a b\r\nX: y",
            "",
        ):
            with self.subTest(url), self.assertRaises(w.Refused):
                w.check_url(url, resolve)
        target = w.check_url("http://h.example/a.mp3?x=1", resolve)
        self.assertEqual(
            (target.host, target.port, target.ip, target.path),
            ("h.example", 443, PUBLIC, "/a.mp3?x=1"),
        )


class DownloadTest(unittest.TestCase):
    resolve = staticmethod(
        resolver({"a.example": PUBLIC, "b.example": PUBLIC, "in.example": "10.0.0.1"})
    )

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        self.dest = os.path.join(self.dir, "audio")

    def get(self, net, url="https://a.example/x", max_bytes=100):
        w.download(url, self.dest, max_bytes, resolve=self.resolve, connect=net)

    def redirect(self, to):
        return FakeResponse(302, headers={"Location": to})

    def test_follows_public_redirects_on_the_checked_address(self):
        net = FakeNet(self.redirect("http://b.example/y"), FakeResponse(body=b"abc"))
        self.get(net)
        self.assertEqual(Path(self.dest).read_bytes(), b"abc")
        self.assertEqual([r[0] for r in net.requests], ["a.example", "b.example"])
        for request in net.requests:
            self.assertEqual(request[1:3], (443, PUBLIC))
            self.assertNotIn("Authorization", request[4])

    def test_redirect_to_a_private_address_is_refused(self):
        for to in ("https://in.example/", "https://127.0.0.1/", "file:///etc/passwd"):
            net = FakeNet(self.redirect(to))
            with self.subTest(to), self.assertRaises(w.Refused):
                self.get(net)
            self.assertEqual(len(net.requests), 1)

    def test_redirect_loop_stops(self):
        with self.assertRaises(w.DownloadError):
            self.get(FakeNet(*[self.redirect("/x") for _ in range(20)]))

    def test_size_cap(self):
        for response in (
            FakeResponse(body=b"a" * 101),
            FakeResponse(headers={"Content-Length": "1000"}),
        ):
            with self.assertRaises(w.DownloadError):
                self.get(FakeNet(response))

    def test_truncated_or_failed(self):
        for response in (
            FakeResponse(body=b"abc", headers={"Content-Length": "10"}),
            FakeResponse(404),
            FakeResponse(body=b""),
        ):
            with self.assertRaises(w.DownloadError):
                self.get(FakeNet(response))


def tone(seconds, level=0.5):
    n = int(seconds * w.RATE)
    return array.array("f", (level if i % 2 else -level for i in range(n)))


def stream(samples):
    return io.BytesIO(samples.tobytes())


class ChunkTest(unittest.TestCase):
    def test_contiguous_bounded_and_cut_in_silence(self):
        audio = tone(12) + tone(1, 0) + tone(12) + tone(1, 0) + tone(50)
        chunks = list(w.chunks(stream(audio), min_seconds=8, max_seconds=20))
        self.assertEqual(sum(len(c[2]) for c in chunks), len(audio))
        self.assertEqual(chunks[0][0], 0)
        for before, after in itertools.pairwise(chunks):
            self.assertAlmostEqual(before[1], after[0])
        for start, end, pcm in chunks:
            self.assertLessEqual(end - start, 20)
            self.assertAlmostEqual(end - start, len(pcm) / w.RATE)
        self.assertTrue(12 <= chunks[0][1] <= 13, chunks[0][1])
        self.assertTrue(25 <= chunks[1][1] <= 26, chunks[1][1])

    def test_short_and_empty(self):
        self.assertEqual(len(list(w.chunks(stream(tone(1))))), 1)
        self.assertEqual(list(w.chunks(stream(array.array("f")))), [])


@unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg not installed")
class DecodeTest(unittest.TestCase):
    def test_decodes_wav_and_refuses_playlists(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "a")
            samples = array.array("h", [1000, -1000] * w.RATE)
            with wave.open(path, "wb") as out:
                out.setnchannels(1)
                out.setsampwidth(2)
                out.setframerate(w.RATE)
                out.writeframes(samples.tobytes())
            with w.decoded(path) as pcm:
                total = sum(len(c[2]) for c in w.chunks(pcm))
            self.assertAlmostEqual(total / w.RATE, 2, places=1)

            playlist = os.path.join(directory, "b")
            Path(playlist).write_text(f"ffconcat version 1.0\nfile '{path}'\n")
            with self.assertRaises(w.AudioError), w.decoded(playlist) as pcm:
                list(w.chunks(pcm))


class FakeApi:
    def __init__(self, renew_ok=True, submit=True):
        self.calls = []
        self.renew_ok = renew_ok
        self.answer = submit

    def renew(self, job):
        return self.renew_ok

    def submit(self, job, segments, model):
        self.calls.append(("submit", segments))
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer

    def fail(self, job, error, release):
        self.calls.append(("fail", release))

    @property
    def submitted(self):
        return [value for kind, value in self.calls if kind == "submit"]

    @property
    def failures(self):
        return [value for kind, value in self.calls if kind == "fail"]


class RunJobTest(unittest.TestCase):
    job = {
        "job_id": 1,
        "lease_id": "l",
        "audio_url": "https://a.example/x",
        "duration_seconds": 60,
    }

    def run_job(self, transcribe, api=None, stop=None, job=None, download=None):
        api = api or FakeApi()
        with tempfile.TemporaryDirectory() as directory:

            def fake_download(url, dest, max_bytes, **kwargs):
                Path(dest).write_bytes(b"audio")

            result = w.run_job(
                api,
                job or self.job,
                transcribe,
                directory,
                stop or threading.Event(),
                download=download or fake_download,
                renew_every=0.01,
            )
            self.assertEqual(os.listdir(directory), [])
        return result, api.calls

    def test_submits(self):
        segments = [{"start": 0, "end": 1, "text": "hi"}]
        result, calls = self.run_job(lambda path, cancel: segments)
        self.assertEqual((result, calls), ("submitted", [("submit", segments)]))

    def test_stop_releases(self):
        stop = threading.Event()

        def transcribe(path, cancel):
            stop.set()
            self.assertTrue(cancel.wait(2))
            raise w.Cancelled()

        result, calls = self.run_job(transcribe, stop=stop)
        self.assertEqual((result, calls), ("released", [("fail", True)]))

    def test_lost_lease_says_nothing(self):
        def transcribe(path, cancel):
            self.assertTrue(cancel.wait(2))
            raise w.Cancelled()

        result, calls = self.run_job(transcribe, api=FakeApi(renew_ok=False))
        self.assertEqual((result, calls), ("lost", []))

    def test_errors_are_reported(self):
        def broken(path, cancel):
            raise w.AudioError("bad audio")

        self.assertEqual(self.run_job(broken), ("failed", [("fail", False)]))
        self.assertEqual(self.run_job(lambda p, c: []), ("failed", [("fail", False)]))

    def test_too_long_is_refused_before_download(self):
        def never(*args, **kwargs):
            raise AssertionError("downloaded")

        result, calls = self.run_job(
            None, job={**self.job, "duration_seconds": 10**6}, download=never
        )
        self.assertEqual((result, calls), ("failed", [("fail", False)]))


class DripServer:
    """Sends `head`, then one byte every 50 ms, for as long as it is read."""

    def __init__(self, head=b"", drip=b"x"):
        self.head, self.drip = head, drip
        self.done = threading.Event()
        self.listener = socket.socket()
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen()
        self.port = self.listener.getsockname()[1]
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self):
        try:
            client, _ = self.listener.accept()
            with client:
                client.sendall(self.head)
                while not self.done.wait(0.05):
                    client.sendall(self.drip)
        except OSError:
            pass

    def close(self):
        self.done.set()
        self.listener.close()


class SlowDripTest(unittest.TestCase):
    HEAD = b"HTTP/1.1 200 OK\r\nContent-Length: 100000\r\n\r\n"
    TLS_RECORD = b"\x16\x03\x03\x40\x00"

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)

    def fetch(self, head, drip=b"x", tls=False, cancel=None):
        server = DripServer(head, drip)
        self.addCleanup(server.close)

        class Local(w.PinnedConnection):
            def wrap(self, sock):
                return super().wrap(sock) if tls else sock

        def connect(host, port, ip, timeout):
            return Local(host, server.port, "127.0.0.1", timeout)

        w.download(
            "https://a.example/a.mp3",
            os.path.join(self.dir, "audio"),
            10**6,
            resolver({"a.example": PUBLIC}),
            connect,
            cancel,
        )

    def assert_stops(self, error, **kwargs):
        started = time.monotonic()
        outcome = []

        def run():
            try:
                self.fetch(**kwargs)
            except Exception as e:
                outcome.append(e)

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        thread.join(5)
        self.assertFalse(thread.is_alive(), "still downloading")
        self.assertIsInstance(outcome[0], error)
        self.assertLess(time.monotonic() - started, 5)

    def test_deadline_during_tls_headers_and_body(self):
        stages = {
            "tls": {"head": self.TLS_RECORD, "tls": True},
            "headers": {"head": b"HTTP/1.1 200 OK\r\nX: "},
            "body": {"head": self.HEAD},
            "body without a length": {"head": b"HTTP/1.0 200 OK\r\n\r\n"},
        }
        for stage, kwargs in stages.items():
            with self.subTest(stage), mock.patch.object(w, "DOWNLOAD_DEADLINE", 0.5):
                self.assert_stops(w.DownloadError, **kwargs)

    def test_cancel_while_dripping(self):
        cancel = threading.Event()
        threading.Timer(0.5, cancel.set).start()
        self.assert_stops(w.Cancelled, head=b"HTTP/1.1 200 OK\r\nX: ", cancel=cancel)


class SilentFfmpegTest(unittest.TestCase):
    """A decoder that hangs without writing anything."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        fake = os.path.join(self.dir, "ffmpeg")
        with open(fake, "w") as f:
            f.write("#!/bin/sh\nexec sleep 30\n")
        os.chmod(fake, 0o755)
        path = self.dir + os.pathsep + os.environ["PATH"]
        patcher = mock.patch.dict(os.environ, {"PATH": path})
        patcher.start()
        self.addCleanup(patcher.stop)

    def decode(self, cancel=None):
        started = time.monotonic()
        try:
            with w.decoded("x", cancel) as stream:
                list(w.chunks(stream))
        finally:
            self.assertLess(time.monotonic() - started, 5)

    def test_killed_on_cancel(self):
        cancel = threading.Event()
        threading.Timer(0.3, cancel.set).start()
        with self.assertRaises(w.Cancelled):
            self.decode(cancel)

    def test_killed_at_the_time_limit(self):
        with mock.patch.object(w, "FFMPEG_LIMIT", 0.3):
            with self.assertRaises(w.AudioError):
                self.decode()

    def test_stderr_is_discarded(self):
        with mock.patch.object(w, "FFMPEG_LIMIT", 0.1):
            with mock.patch.object(
                subprocess, "Popen", wraps=subprocess.Popen
            ) as popen:
                with self.assertRaises(w.AudioError):
                    self.decode()
        self.assertEqual(popen.call_args.kwargs["stderr"], subprocess.DEVNULL)


class Queue:
    """Retyped as work() sees it."""

    def __init__(self, stop, jobs=50, hosts=1):
        self.stop = stop
        self.waiting = [
            {
                "job_id": n,
                "lease_id": f"lease-{n}",
                "episode_id": n,
                "kind": "queued",
                "audio_url": f"https://h{n % hosts}.example/a.mp3",
            }
            for n in range(1, jobs + 1)
        ]
        self.claims = 0
        self.reports = []
        self.submitted = []

    def claim(self):
        self.claims += 1
        if not self.waiting or self.claims > 60:
            self.stop.set()
            return None
        return dict(self.waiting[0])

    def renew(self, job):
        return True

    def fail(self, job, error, release):
        self.reports.append((job["episode_id"], release))
        if not release:
            self.waiting.pop(0)
        return True

    def submit(self, job, segments, model):
        self.submitted.append(job["episode_id"])
        self.waiting.pop(0)
        return True


class Attempts(Queue):
    """Counts attempts as Retyped does, and can be cut off."""

    def __init__(self, stop, dead, good):
        super().__init__(stop, jobs=dead + good)
        for job in self.waiting[:dead]:
            job["audio_url"] = f"https://dead{job['job_id']}.example/a.mp3"
        self.attempts, self.failed, self.released = {}, [], []
        self.outage = self.claims_during_outage = 0

    def claim(self):
        self.claims_during_outage += bool(self.outage)
        if not self.waiting:
            self.stop.set()
            return None
        return dict(self.waiting[0])

    def fail(self, job, error, release):
        if self.outage:
            self.outage -= 1
            raise w.Unreachable("URLError")
        episode = job["episode_id"]
        if release:
            self.released.append(episode)
            return True
        self.attempts[episode] = self.attempts.get(episode, 0) + 1
        if self.attempts[episode] == 3:
            self.failed.append(episode)
            self.waiting.pop(0)
        return True


class Pauses(threading.Event):
    """A stop event that records waits instead of sleeping."""

    def __init__(self, limit=8):
        super().__init__()
        self.waits, self.limit = [], limit

    def wait(self, timeout=None):
        self.waits.append(timeout)
        if len(self.waits) >= self.limit:
            self.set()
        return self.is_set()


class Model:
    def __init__(self, behaviour):
        self.behaviour = behaviour
        self.self_tests = 0

    def transcribe(self, path, cancel):
        testing = path.endswith("self-test.wav")
        self.self_tests += testing
        return self.behaviour(testing, self)

    def close(self, kill=False):
        pass


GOOD = [{"start": 0, "end": 1, "text": "hello"}]


def fake_download(url, path, max_bytes, cancel=None):
    Path(path).write_bytes(b"audio")


class BreakerTest(unittest.TestCase):
    def setUp(self):
        self.cache = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.cache)

    def work(self, api, model, stop, download=fake_download):
        with mock.patch.object(w, "MIN_FREE_BYTES", 0):
            with mock.patch.object(w, "download", download):
                w.work(api, model, self.cache, stop)

    def test_broken_model_stops_claiming_and_burns_no_attempt(self):
        def broken(testing, model):
            raise w.ModelError("the model process crashed or hung")

        stop = Pauses()
        api = Queue(stop)
        self.work(api, Model(broken), stop)
        self.assertEqual(api.claims, 1)
        self.assertEqual(api.reports, [(1, True)])
        self.assertEqual(stop.waits[:3], [300, 600, 1200])

    def test_resumes_after_a_passing_self_test(self):
        def recovers(testing, model):
            if model.self_tests < 3:
                raise OSError("no memory")
            return GOOD

        stop = Pauses()
        api = Queue(stop, jobs=2)
        self.work(api, Model(recovers), stop)
        self.assertEqual(api.submitted, [1, 2])
        self.assertEqual(api.reports, [(1, True)])

    def test_three_failures_in_a_row_pause_even_if_the_self_test_passes(self):
        def silent(testing, model):
            return []

        stop = Pauses(limit=1)
        api = Queue(stop)
        self.work(api, Model(silent), stop)
        self.assertEqual(api.claims, 3)
        self.assertEqual(api.reports, [(1, True)] * 3)

    def test_an_episode_that_keeps_failing_is_given_up_on(self):
        def poison(testing, model):
            if testing or model.good:
                return GOOD
            raise w.ModelError("the model process crashed or hung")

        model = Model(poison)
        model.good = False
        stop = Pauses()
        api = Queue(stop, jobs=2)
        api.fail_real = api.fail

        def fail(job, error, release):
            api.fail_real(job, error, release)
            model.good = not release

        api.fail = fail
        self.work(api, model, stop)
        self.assertEqual(api.reports, [(1, True)] * 3 + [(1, False)])
        self.assertEqual(api.submitted, [2])

    def test_bad_audio_is_the_audios_fault(self):
        def undecodable(testing, model):
            if testing:
                return []
            raise w.AudioError("ffmpeg could not decode the audio")

        stop = Pauses(limit=100)
        api = Queue(stop, jobs=5)
        self.work(api, Model(undecodable), stop)
        self.assertEqual(api.reports, [(n, False) for n in range(1, 6)])

    def test_undecodable_because_ffmpeg_is_broken(self):
        def no_ffmpeg(testing, model):
            raise w.AudioError("ffmpeg could not decode the audio")

        stop = Pauses(limit=2)
        api = Queue(stop)
        self.work(api, Model(no_ffmpeg), stop)
        self.assertEqual((api.claims, api.reports), (1, [(1, True)]))

    def test_unreachable_audio_hosts(self):
        def offline(url, path, max_bytes, cancel=None):
            raise w.NetworkError("download failed: OSError")

        # Retyped takes the reports, so our network works: every failure uses an
        # attempt. Several hosts in a row still slow the claiming down.
        for hosts, paused in ((50, True), (1, False)):
            with self.subTest(hosts=hosts):
                stop = Pauses(limit=20)
                api = Queue(stop, hosts=hosts)
                self.work(api, Model(lambda *_: GOOD), stop, offline)
                self.assertFalse(any(released for _, released in api.reports))
                self.assertEqual(w.BREAKER_SECONDS in stop.waits, paused)

    def test_dead_hosts_ahead_of_good_episodes_do_not_block_them(self):
        def dead_first(url, path, max_bytes, cancel=None):
            if "dead" in url:
                raise w.NetworkError("could not resolve the audio host")
            fake_download(url, path, max_bytes)

        stop = Pauses(limit=200)
        api = Attempts(stop, dead=3, good=10)
        self.work(api, Model(lambda *_: GOOD), stop, dead_first)
        self.assertEqual(api.submitted, list(range(4, 14)))
        self.assertEqual(api.failed, [1, 2, 3])
        self.assertEqual(api.attempts, {1: 3, 2: 3, 3: 3})

    def test_a_total_outage_uses_no_attempts(self):
        stop = Pauses(limit=200)
        api = Attempts(stop, dead=0, good=5)
        cut = []

        def offline(url, path, max_bytes, cancel=None):
            # The network goes just after a claim and stays away for a long while.
            if not cut:
                cut.append(True)
                api.outage = 30
            if api.outage:
                raise w.NetworkError("download failed: OSError")
            fake_download(url, path, max_bytes)

        self.work(api, Model(lambda *_: GOOD), stop, offline)
        self.assertEqual(api.attempts, {})
        self.assertEqual(api.failed, [])
        self.assertEqual(api.released, [1])
        self.assertEqual(api.claims_during_outage, 0)
        self.assertEqual(api.submitted, [1, 2, 3, 4, 5])
        self.assertLessEqual(max(stop.waits), 900)

    def test_a_disk_that_cannot_be_written_is_not_the_audios_fault(self):
        response = FakeResponse(body=b"audio")
        with self.assertRaises(w.WorkerFault):
            w._save(response, "/dev/full", 100, time.monotonic() + 5, None)


class OutboxTest(unittest.TestCase):
    JOB = {
        "job_id": 7,
        "lease_id": "abc",
        "episode_id": 70,
        "audio_url": "https://a.example/a.mp3",
        "kind": "queued",
    }

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        self.outbox = w.Outbox(self.dir)

    def run_job(self, api, stop=None):
        return w.run_job(
            api,
            dict(self.JOB),
            lambda path, cancel: GOOD,
            self.dir,
            stop or Pauses(limit=100),
            download=fake_download,
            outbox=self.outbox,
        )

    def test_an_outage_keeps_the_transcript_across_a_restart(self):
        api = FakeApi(submit=w.Unreachable("down"))
        self.assertEqual(self.run_job(api), "saved")
        self.assertEqual(api.failures, [])
        api = FakeApi()
        w.flush(api, w.Outbox(self.dir))
        self.assertEqual(api.submitted, [GOOD])
        self.assertEqual(w.Outbox(self.dir).items(), [])

    def test_stopping_saves_rather_than_releases(self):
        stop = Pauses(limit=1)
        api = FakeApi(submit=w.Unreachable("down"))
        self.assertEqual(self.run_job(api, stop), "saved")
        self.assertEqual(api.failures, [])
        self.assertEqual(len(self.outbox.items()), 1)

    def test_a_server_error_on_one_does_not_hold_back_the_rest(self):
        api, sent = w.Api("https://retyped.example", "t" * 40, "mt1"), []

        def answer(request, timeout):
            url = request.full_url
            sent.append(url.split("/")[-2])
            if "/jobs/1/" in url:
                raise urllib.error.HTTPError(url, 500, "boom", {}, None)
            response = mock.MagicMock(status=200)
            response.__enter__.return_value = response
            response.read.return_value = b""
            return response

        api.opener = mock.Mock(open=answer)
        for n in (1, 2, 3):
            self.outbox.save(dict(self.JOB, job_id=n), GOOD)
        w.flush(api, self.outbox)
        self.assertEqual(sent, ["1", "2", "3"])
        self.assertEqual([i["job"]["job_id"] for i in self.outbox.items()], [1])

    def test_nothing_more_is_sent_once_retyped_cannot_be_reached(self):
        api = FakeApi(submit=w.Unreachable("down"))
        for n in (1, 2):
            self.outbox.save(dict(self.JOB, job_id=n), GOOD)
        w.flush(api, self.outbox)
        self.assertEqual(len(api.submitted), 1)
        self.assertEqual(len(self.outbox.items()), 2)

    def test_verdicts(self):
        for answer, kept, failures in (
            (True, 0, 0),
            (False, 0, 0),
            (w.ApiError(400), 0, 1),
            (w.ApiError(401), 1, 0),
            (w.Unreachable("down"), 1, 0),
        ):
            with self.subTest(answer=str(answer)):
                self.outbox.save(self.JOB, GOOD)
                api = FakeApi(submit=answer)
                w.flush(api, self.outbox)
                self.assertEqual(len(self.outbox.items()), kept)
                self.assertEqual(len(api.failures), failures)
                self.outbox.remove(7)

    def test_bounded_and_private(self):
        with mock.patch.object(w, "MAX_SAVED", 3):
            for n in range(5):
                self.assertTrue(self.outbox.save({**self.JOB, "job_id": n}, GOOD))
        self.assertEqual([i["job"]["job_id"] for i in self.outbox.items()], [2, 3, 4])
        for name in os.listdir(self.dir):
            mode = os.stat(os.path.join(self.dir, name)).st_mode
            self.assertEqual(mode & 0o077, 0)
        with mock.patch.object(w, "MAX_SAVED_BYTES", 10):
            self.assertFalse(self.outbox.save(self.JOB, GOOD))

    def test_junk_and_old_files_are_dropped(self):
        Path(self.dir, "1.json").write_text("{not json")
        Path(self.dir, "2.json.tmp").write_text("half")
        Path(self.dir, "notes.txt").write_text("not ours")
        self.outbox.save(self.JOB, GOOD)
        with mock.patch.object(w, "MAX_SAVED_AGE", -1):
            self.assertEqual(self.outbox.items(), [])
        self.assertEqual(os.listdir(self.dir), ["notes.txt"])

    def test_a_saved_episode_claimed_again_is_not_transcribed_again(self):
        self.outbox.save(self.JOB, GOOD)
        stop = Pauses()
        api = Queue(stop, jobs=1)
        api.waiting[0].update(episode_id=70, job_id=7, lease_id="new")
        real, seen = api.submit, []

        def submit(job, segments, model):
            seen.append(job["lease_id"])
            if job["lease_id"] != "new":
                raise w.ApiError(429)
            return real(job, segments, model)

        api.submit = submit

        def never(testing, model):
            raise AssertionError("transcribed again")

        with mock.patch.object(w, "MIN_FREE_BYTES", 0):
            w.work(api, Model(never), self.dir, stop, outbox=self.outbox)
        self.assertEqual(seen, ["abc", "new"])
        self.assertEqual(self.outbox.items(), [])


class TokenTest(unittest.TestCase):
    def test_only_a_private_file_is_read(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "token")
            Path(path).write_text("s" * 40 + "\n")
            os.chmod(path, 0o644)
            with self.assertRaises(SystemExit) as caught:
                w.read_token(path)
            self.assertNotIn("sss", str(caught.exception))
            os.chmod(path, 0o600)
            self.assertEqual(w.read_token(path), "s" * 40)

    def test_api_needs_https_and_follows_no_redirects(self):
        with self.assertRaises(SystemExit):
            w.Api("http://retyped.example/api", "t", "mt1")
        self.assertIsNone(
            w.NoRedirect().redirect_request(None, None, 302, "", {}, "https://x/")
        )


if __name__ == "__main__":
    unittest.main()
