"""
Contract for speaker turns in the worker.

Requires
- ffmpeg. The diarizer is a fake script and the model is stubbed.

Ensures
- With a diarizer configured and asked for, audio is cut at speaker turns,
  tiny turns are merged, no piece is longer than the ASR limit, and each
  segment says who spoke.
- A diarizer that is missing, fails, times out, prints nonsense or is given
  audio that is too long leaves plain transcription, never an error.

Invariants
- The pieces cover the audio exactly once, whatever the diarizer says.
- A cancel still cancels.
"""

import array
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
import wave
from concurrent import futures
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import retyped_worker as w


def seg(start, end, speaker):
    return {"start": start, "end": end, "speaker": speaker}


class TurnsTest(unittest.TestCase):
    def test_overlaps_gaps_and_interjections_make_a_partition(self):
        turns = w.speaker_turns(
            [
                seg(0.0, 8.0, 1),
                seg(2.0, 2.5, 2),  # inside speaker 1's turn
                seg(7.0, 15.0, 2),  # overlaps: cut in the middle
                seg(17.0, 30.0, 1),  # gap: cut in the middle
                seg(30.0, 40.0, 1),
            ]
        )
        self.assertEqual(turns, [(0.0, 1), (7.5, 2), (16.0, 1)])

    def test_tiny_turns_join_a_neighbour(self):
        turns = w.speaker_turns(
            [seg(0, 0.4, 2), seg(0.4, 10, 1), seg(10, 10.5, 2), seg(10.5, 20, 1)]
        )
        self.assertEqual(turns, [(0.0, 1)])

    def test_segments_need_not_be_sorted(self):
        turns = w.speaker_turns([seg(10, 20, 2), seg(0, 10, 1)])
        self.assertEqual(turns, [(0.0, 1), (10.0, 2)])

    def test_nonsense_is_refused(self):
        good = seg(0, 5, 1)
        for bad in (
            None,
            {},
            {"segments": "x"},
            {"segments": []},
            {"segments": [good, seg(-1, 2, 1)]},
            {"segments": [good, seg(5, 4, 1)]},
            {"segments": [good, seg("0", 2, 1)]},
            {"segments": [good, seg(float("nan"), 2, 1)]},
            {"segments": [good, seg(0, float("inf"), 1)]},
            {"segments": [good, seg(0, 2, True)]},
            {"segments": [good, seg(0, 2, 0)]},
            {"segments": [good, seg(0, 2, 99)]},
            {"segments": [good, "x"]},
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                w.parse_diarization(json.dumps(bad))
        with self.assertRaises(ValueError):
            w.parse_diarization("not json")
        with self.assertRaises(ValueError):
            w.parse_diarization("[" * 100000)


def audio(seconds):
    """Samples that are all different, so a lost or repeated one shows."""
    count = int(seconds * w.RATE)
    return array.array("f", ((i % 9973) / 9973 for i in range(count)))


class TurnChunksTest(unittest.TestCase):
    def cut(self, seconds, turns):
        samples = audio(seconds)
        pieces = list(w.chunks(io.BytesIO(samples.tobytes()), turns=turns))
        joined = array.array("f")
        for _, _, piece, _ in pieces:
            joined.extend(piece)
        self.assertEqual(joined, samples)
        for start, end, piece, _ in pieces:
            self.assertTrue(piece)
            self.assertLessEqual(end - start, w.CHUNK_MAX_SECONDS)
        for before, after in zip(pieces, pieces[1:]):
            self.assertEqual(before[1], after[0])
        return [(start, end, speaker) for start, end, _, speaker in pieces]

    def test_cut_at_turns(self):
        self.assertEqual(
            self.cut(12, [(0.0, 1), (5.0, 2), (9.0, 1)]),
            [(0, 5, 1), (5, 9, 2), (9, 12, 1)],
        )

    def test_long_turns_are_capped_and_keep_their_speaker(self):
        pieces = self.cut(75, [(0.0, 1), (50.0, 2), (71.0, 1)])
        self.assertIn(50, [start for start, _, _ in pieces])
        self.assertIn(71, [start for start, _, _ in pieces])
        for start, end, speaker in pieces:
            self.assertEqual(speaker, 1 if start < 50 or start >= 71 else 2)
            # A cap never leaves a sliver before the next turn.
            self.assertGreaterEqual(end - start, 4)

    def test_turns_past_the_end_of_the_audio_are_ignored(self):
        self.assertEqual(self.cut(5, [(0.0, 1), (100.0, 2)]), [(0, 5, 1)])

    def test_without_turns_nothing_changes(self):
        samples = audio(45)
        plain = list(w.chunks(io.BytesIO(samples.tobytes())))
        self.assertEqual(len(plain[0]), 3)
        self.assertEqual(sum(len(p) for _, _, p in plain), len(samples))


FAKE = """#!{python}
import sys, time
mode = {mode!r}
if mode == "fail":
    sys.exit(3)
if mode == "hang":
    time.sleep(60)
if mode == "garbage":
    print("boom")
elif mode == "huge":
    while True:
        sys.stdout.write("x" * 1000000)
else:
    assert sys.argv[1] == "diarize" and sys.argv[2].endswith(".wav"), sys.argv
    assert "--offline" in sys.argv
    print({output!r})
"""

OUTPUT = json.dumps({"segments": [seg(0, 3, 1), seg(3, 6, 2)]})


@unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg not installed")
class DiarizerCase(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.audio = os.path.join(self.directory.name, "audio")
        with wave.open(self.audio, "wb") as out:
            out.setnchannels(1)
            out.setsampwidth(2)
            out.setframerate(w.RATE)
            out.writeframes(b"\x00\x01" * w.RATE * 6)

    def diarizer(self, mode="ok", output=OUTPUT, **kwargs):
        path = os.path.join(self.directory.name, f"diarizer-{mode}")
        with open(path, "w") as f:
            f.write(FAKE.format(python=sys.executable, mode=mode, output=output))
        os.chmod(path, 0o755)
        return w.Diarizer(path, "model.gguf", **kwargs)


class DiarizerTest(DiarizerCase):
    def test_turns(self):
        turns = self.diarizer().turns(self.audio, threading.Event())
        self.assertEqual(turns, [(0.0, 1), (3.0, 2)])
        self.assertNotIn("diarize.wav", os.listdir(self.directory.name))

    def test_every_failure_means_no_turns(self):
        missing = w.Diarizer("/nonexistent/diarizer", "model.gguf")
        for diarizer in (
            missing,
            self.diarizer("fail"),
            self.diarizer("garbage"),
            self.diarizer("huge", timeout=20),
            self.diarizer("hang", timeout=1),
            self.diarizer(max_seconds=2),
        ):
            with self.subTest(diarizer.command), self.assertLogs(w.log, "WARNING"):
                self.assertIsNone(diarizer.turns(self.audio, threading.Event()))

    def test_undecodable_audio_means_no_turns(self):
        with open(self.audio, "wb") as f:
            f.write(b"not audio")
        with self.assertLogs(w.log, "WARNING"):
            self.assertIsNone(self.diarizer().turns(self.audio, threading.Event()))

    def test_cancel_stops_the_diarizer(self):
        cancel = threading.Event()
        threading.Timer(0.5, cancel.set).start()
        started = time.monotonic()
        with self.assertRaises(w.Cancelled):
            self.diarizer("hang").turns(self.audio, cancel)
        self.assertLess(time.monotonic() - started, 20)


class EngineTest(DiarizerCase):
    def transcribe(self, diarizer, **kwargs):
        engine = w.Engine("lib", "model", 2, diarizer)
        engine.pool = futures.ThreadPoolExecutor(2)
        self.addCleanup(engine.pool.shutdown)
        with mock.patch.object(w, "_transcribe_chunk", lambda s: f"{len(s)} samples"):
            return engine.transcribe(self.audio, threading.Event(), **kwargs)

    PLAIN = [{"start": 0.0, "end": 6.0, "text": "96000 samples"}]

    def test_segments_say_who_spoke(self):
        self.assertEqual(
            self.transcribe(self.diarizer(), diarize=True),
            [
                {"start": 0.0, "end": 3.0, "text": "48000 samples", "speaker": 1},
                {"start": 3.0, "end": 6.0, "text": "48000 samples", "speaker": 2},
            ],
        )

    def test_not_asked_or_not_configured_or_broken_is_plain(self):
        diarizer = self.diarizer()
        with mock.patch.object(diarizer, "turns") as turns:
            self.assertEqual(self.transcribe(diarizer), self.PLAIN)
        turns.assert_not_called()
        self.assertEqual(self.transcribe(None, diarize=True), self.PLAIN)
        with self.assertLogs(w.log, "WARNING"):
            self.assertEqual(
                self.transcribe(self.diarizer("fail"), diarize=True), self.PLAIN
            )


class RunJobTest(unittest.TestCase):
    def test_only_a_job_that_asks_is_diarized(self):
        for job, expected in (
            ({}, {}),
            ({"diarize": False}, {}),
            ({"diarize": "yes"}, {}),
            ({"diarize": True}, {"diarize": True}),
        ):
            seen = []

            def transcribe(path, cancel, **kwargs):
                seen.append(kwargs)
                return [{"start": 0, "end": 1, "text": "hi"}]

            api = mock.Mock()
            api.submit.return_value = True
            with tempfile.TemporaryDirectory() as cache:
                w.run_job(
                    api,
                    {"job_id": 1, "lease_id": "l", "audio_url": "u", **job},
                    transcribe,
                    cache,
                    threading.Event(),
                    download=lambda *a, **k: None,
                )
            self.assertEqual(seen, [expected], job)


class ConfigTest(unittest.TestCase):
    def test_diarizer_needs_both_settings(self):
        self.assertIsNone(w.configured_diarizer({}))
        self.assertIsNone(w.configured_diarizer({"RETYPED_WORKER_DIARIZER": "/x"}))
        diarizer = w.configured_diarizer(
            {
                "RETYPED_WORKER_DIARIZER": "/x",
                "RETYPED_WORKER_DIARIZER_MODEL": "/m.gguf",
            }
        )
        self.assertEqual(diarizer.command, "/x")

    def test_a_bad_number_does_not_stop_the_worker(self):
        with self.assertLogs(w.log, "WARNING"):
            diarizer = w.configured_diarizer(
                {
                    "RETYPED_WORKER_DIARIZER": "/x",
                    "RETYPED_WORKER_DIARIZER_MODEL": "/m.gguf",
                    "RETYPED_WORKER_DIARIZE_TIMEOUT": "soon",
                }
            )
        self.assertEqual(diarizer.timeout, w.DIARIZE_TIMEOUT)


if __name__ == "__main__":
    unittest.main()
