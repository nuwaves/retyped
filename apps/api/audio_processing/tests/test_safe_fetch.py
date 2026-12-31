import shutil
import subprocess
import tempfile
import threading
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import requests
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from audio_processing.admin import dashboard_views
from audio_processing.models import Episode, Podcast
from audio_processing.models.mixins import audio_chunking
from audio_processing.transcript_manager import fetch_transcript
from audio_processing.utils import safe_fetch

RSS = (
    b'<?xml version="1.0"?><rss version="2.0"><channel><title>T</title>'
    b"<item><title>E</title></item></channel></rss>"
)


class _Server:
    """A loopback HTTP server that records the paths it was asked for."""

    def __init__(self, host="127.0.0.1", redirect_to=None, body=b"ok"):
        self.hits = []
        server = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                server.hits.append(self.path)
                if redirect_to:
                    self.send_response(302)
                    self.send_header("Location", redirect_to)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.httpd = ThreadingHTTPServer((host, 0), Handler)
        self.url = f"http://{host}:{self.httpd.server_port}/file"

    def __enter__(self):
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()


def _only(*allowed):
    """Treat these loopback addresses as public, for a local test server."""
    return patch.object(safe_fetch, "is_public", lambda a: a in allowed)


class AddressTest(SimpleTestCase):
    def test_public_addresses(self):
        for address in ("1.1.1.1", "93.184.216.34", "2606:4700:4700::1111"):
            self.assertTrue(safe_fetch.is_public(address), address)

    def test_other_addresses(self):
        for address in (
            "127.0.0.1",
            "10.0.0.1",
            "172.18.0.2",
            "192.168.1.1",
            "169.254.169.254",
            "100.64.0.1",
            "0.0.0.0",
            "224.0.0.1",
            "::1",
            "fd00::1",
            "fe80::1%eth0",
            "::ffff:127.0.0.1",
            "64:ff9b::a00:1",
            "2002:7f00:1::",
        ):
            self.assertFalse(safe_fetch.is_public(address), address)


class SafeGetTest(SimpleTestCase):
    def test_non_public_host_is_not_contacted(self):
        with _Server() as server:
            for url in (server.url, server.url.replace("127.0.0.1", "localhost")):
                with self.assertRaises(requests.RequestException):
                    safe_fetch.get(url, timeout=5)
            self.assertEqual(server.hits, [])

    def test_redirect_hops_are_checked(self):
        with (
            _Server(host="127.0.0.2") as inner,
            _Server(redirect_to=inner.url) as outer,
            _only("127.0.0.1"),
        ):
            with self.assertRaises(requests.RequestException):
                safe_fetch.get(outer.url, timeout=5)
            self.assertEqual(len(outer.hits), 1)
            self.assertEqual(inner.hits, [])

    def test_redirect_between_allowed_hosts_is_followed(self):
        with (
            _Server(body=b"audio") as inner,
            _Server(redirect_to=inner.url) as outer,
            _only("127.0.0.1"),
        ):
            self.assertEqual(safe_fetch.fetch_bytes(outer.url, timeout=5), b"audio")

    def test_size_limit(self):
        with _Server(body=b"x" * 100) as server, _only("127.0.0.1"):
            with self.assertRaises(safe_fetch.DownloadLimitExceeded):
                safe_fetch.fetch_bytes(server.url, max_bytes=99, timeout=5)
            body = safe_fetch.fetch_bytes(server.url, max_bytes=100, timeout=5)
            self.assertEqual(len(body), 100)


@override_settings(AWS_S3_BUCKET="bucket", GROQ_API_KEY="k")
class FeedUrlDownloadTest(TestCase):
    """Every download of a URL that a feed supplied goes through safe_fetch."""

    def setUp(self):
        self.podcast = Podcast.objects.create(
            name="P", url="https://p.example/rss", is_active=True
        )

    def _episode(self, url):
        return Episode.objects.create(
            title="ep",
            podcast=self.podcast,
            raw_audio_url=url,
            release_date=timezone.now(),
        )

    def test_feed(self):
        with _Server(body=RSS) as server:
            self.podcast.url = server.url
            self.assertIsNone(self.podcast.fetch_feed())
            self.assertIsNone(dashboard_views._fetch_feed_preview(server.url)[0])
            self.assertEqual(server.hits, [])

    def test_transcript(self):
        with _Server() as server:
            self.assertIsNone(fetch_transcript(server.url, "txt"))
            self.assertEqual(server.hits, [])

    @patch("audio_processing.models.episode.get_s3_client")
    def test_audio_copy(self, s3):
        with _Server() as server:
            self.assertIsNone(self._episode(server.url).upload_audio_to_s3(server.url))
            self.assertEqual(server.hits, [])
        s3.return_value.upload_fileobj.assert_not_called()

    def test_audio_for_transcription(self):
        with _Server() as server:
            with self.assertRaises(requests.RequestException):
                self._episode(server.url).get_transcript_from_groq()
            self.assertEqual(server.hits, [])

    def test_feed_body_is_only_read_as_content(self):
        with tempfile.NamedTemporaryFile(suffix=".xml") as local:
            local.write(RSS)
            local.flush()
            with patch.object(
                Podcast, "_download_feed", return_value=local.name.encode()
            ):
                feed = self.podcast.fetch_feed()
        self.assertEqual(feed.entries, [])


class AudioConversionTest(SimpleTestCase):
    def test_ffmpeg_is_limited_to_local_audio(self):
        with patch.object(audio_chunking.subprocess, "run") as run:
            with tempfile.NamedTemporaryFile() as source:
                audio_chunking.preprocess_audio(Path(source.name)).unlink()
        command = run.call_args.args[0]
        self.assertEqual(command[command.index("-protocol_whitelist") + 1], "file")
        self.assertIn("-format_whitelist", command)
        self.assertEqual(command[command.index("-i") + 1], f"file:{source.name}")
        self.assertTrue(run.call_args.kwargs["timeout"])

    def test_timeout_is_reported_as_a_failure(self):
        with (
            patch.object(
                audio_chunking.subprocess,
                "run",
                side_effect=subprocess.TimeoutExpired("ffmpeg", 1),
            ),
            tempfile.NamedTemporaryFile() as source,
        ):
            with self.assertRaises(RuntimeError):
                audio_chunking.preprocess_audio(Path(source.name))

    def test_real_conversion(self):
        if not shutil.which("ffmpeg"):
            self.skipTest("ffmpeg is not installed")
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder, "tone.wav")
            with wave.open(str(source), "wb") as wav:
                wav.setnchannels(1)
                wav.setsampwidth(2)
                wav.setframerate(16000)
                wav.writeframes(b"\x00\x00" * 1600)
            audio_chunking.preprocess_audio(source).unlink()
            playlist = Path(folder, "list")
            playlist.write_text("ffconcat version 1.0\nfile tone.wav\n")
            with self.assertRaises(RuntimeError):
                audio_chunking.preprocess_audio(playlist)
