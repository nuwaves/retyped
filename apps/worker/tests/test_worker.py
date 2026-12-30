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
import sys
import tempfile
import threading
import unittest
import wave
from pathlib import Path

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
    def __init__(self, renew_ok=True):
        self.calls = []
        self.renew_ok = renew_ok

    def renew(self, job):
        return self.renew_ok

    def submit(self, job, segments, model):
        self.calls.append(("submit", segments))
        return True

    def fail(self, job, error, release):
        self.calls.append(("fail", release))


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
