"""Segment timestamps kept from Groq verbose_json speech-to-text responses."""

import json
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from audio_processing.models import Episode, Podcast, ProcessingBatch
from audio_processing.models.mixins import audio_chunking

POST = "audio_processing.models.mixins.groq_mixin.requests.post"
GET = "audio_processing.models.mixins.groq_mixin.safe_fetch.get"

VERBOSE = {
    "text": " Hello there. General Kenobi.",
    "segments": [
        {"id": 0, "start": 0.0, "end": 2.123, "text": " Hello there.", "tokens": [1]},
        {"id": 1, "start": 2.123, "end": 4.5, "text": " General Kenobi.", "seek": 0},
    ],
}
EXPECTED = [
    {"start": 0.0, "end": 2.12, "text": "Hello there."},
    {"start": 2.12, "end": 4.5, "text": "General Kenobi."},
]


class ExtractSegmentsTest(SimpleTestCase):
    def test_parses_verbose_json(self):
        self.assertEqual(audio_chunking.extract_segments(VERBOSE), EXPECTED)

    def test_plain_json_has_no_segments(self):
        self.assertIsNone(audio_chunking.extract_segments({"text": "hi"}))
        self.assertIsNone(audio_chunking.extract_segments({"segments": None}))

    def test_skips_malformed_and_empty_segments(self):
        data = {
            "segments": [
                {"start": 0, "end": 1, "text": "  "},
                {"start": "x", "end": 1, "text": "bad"},
                {"end": 1, "text": "no start"},
                {"start": 1, "end": 2, "text": "ok"},
            ]
        }
        self.assertEqual(
            audio_chunking.extract_segments(data),
            [{"start": 1.0, "end": 2.0, "text": "ok"}],
        )

    def test_accepts_pydantic_style_models(self):
        model = MagicMock()
        model.model_dump.return_value = VERBOSE
        self.assertEqual(audio_chunking.extract_segments(model), EXPECTED)


class MergeSegmentTimestampsTest(SimpleTestCase):
    def chunk(self, *segs):
        return {
            "text": " ".join(t for _, _, t in segs),
            "segments": [{"start": s, "end": e, "text": t} for s, e, t in segs],
        }

    def test_chunk_offsets_applied_and_overlap_cut_at_midpoint(self):
        # Chunks of 600s with 10s overlap: second chunk starts at 590s.
        first = self.chunk((0, 5, "a"), (580, 592, "b"), (592, 599, "c"))
        second = self.chunk((0, 2, "b"), (2, 9, "c"), (9, 20, "d"))
        merged = audio_chunking.merge_segment_timestamps([(first, 0), (second, 590000)])
        # Cut is at (590 + 599) / 2 = 594.5s.
        self.assertEqual(
            [(s["start"], s["text"]) for s in merged],
            [(0.0, "a"), (580.0, "b"), (592.0, "c"), (599.0, "d")],
        )
        starts = [s["start"] for s in merged]
        self.assertEqual(starts, sorted(starts))
        self.assertEqual(merged[-1]["end"], 610.0)

    def test_merge_transcripts_keeps_text_and_offsets_segments(self):
        first = self.chunk((0, 5, "one"), (5, 10, "two"))
        second = self.chunk((0, 4, "three"))
        result = audio_chunking.merge_transcripts([(first, 0), (second, 600000)])
        # Text comes from the pre-existing boundary-merge logic, left as it was.
        self.assertEqual(result["text"], "one twothree three")
        self.assertEqual(
            [(s["start"], s["end"], s["text"]) for s in result["segments"]],
            [(0.0, 5.0, "one"), (5.0, 10.0, "two"), (600.0, 604.0, "three")],
        )

    def test_empty_chunks_are_skipped(self):
        merged = audio_chunking.merge_segment_timestamps(
            [({"text": ""}, 0), (self.chunk((0, 1, "x")), 590000)]
        )
        self.assertEqual(merged, [{"start": 590.0, "end": 591.0, "text": "x"}])


@override_settings(GROQ_API_KEY="test-key")
class StoreSegmentsTest(TestCase):
    def setUp(self):
        podcast = Podcast.objects.create(name="Show", url="https://show.example/rss")
        self.episode = Episode.objects.create(
            title="ep",
            podcast=podcast,
            raw_audio_url="https://show.example/ep.mp3",
            release_date=timezone.now(),
        )

    def _download(self, mock_get):
        download = MagicMock()
        download.iter_content.return_value = [b"audio"]
        mock_get.return_value.__enter__.return_value = download

    @patch(POST)
    @patch(GET)
    def test_direct_request_asks_for_segments_and_stores_them(
        self, mock_get, mock_post
    ):
        self._download(mock_get)
        mock_post.return_value.json.return_value = VERBOSE
        text = self.episode.get_transcript_from_groq()

        files = mock_post.call_args.kwargs["files"]
        self.assertEqual(files["response_format"], (None, "verbose_json"))
        self.assertEqual(files["timestamp_granularities[]"], (None, "segment"))
        self.assertEqual(text, VERBOSE["text"])
        self.episode.refresh_from_db()
        self.assertEqual(self.episode.transcript, VERBOSE["text"])
        self.assertEqual(self.episode.transcript_segments, EXPECTED)

    @patch(POST)
    @patch(GET)
    def test_plain_json_response_still_stores_text_only(self, mock_get, mock_post):
        self._download(mock_get)
        mock_post.return_value.json.return_value = {"text": "just text"}
        self.episode.get_transcript_from_groq()
        self.episode.refresh_from_db()
        self.assertEqual(self.episode.transcript, "just text")
        self.assertIsNone(self.episode.transcript_segments)

    @patch("audio_processing.models.mixins.groq_mixin.os.path.getsize")
    @patch("audio_processing.models.mixins.groq_mixin.transcribe_audio_in_chunks")
    @patch(GET)
    def test_chunked_path_stores_merged_segments(
        self, mock_get, mock_chunks, mock_size
    ):
        self._download(mock_get)
        mock_size.return_value = 200 * 1024 * 1024
        mock_chunks.return_value = {"text": "merged", "segments": [*EXPECTED]}
        self.episode.get_transcript_from_groq()
        self.episode.refresh_from_db()
        self.assertEqual(self.episode.transcript, "merged")
        self.assertEqual(self.episode.transcript_segments, EXPECTED)

    def test_batch_request_asks_for_verbose_json(self):
        body = self.episode.batch_transcription_request()["body"]
        self.assertEqual(body["response_format"], "verbose_json")
        self.assertEqual(body["timestamp_granularities"], ["segment"])

    def test_batch_output_line_stores_segments(self):
        line = json.dumps(
            {
                "custom_id": f"episode-{self.episode.id}",
                "response": {"status_code": 200, "body": VERBOSE},
                "error": None,
            }
        )
        self.assertTrue(ProcessingBatch._apply_result_line(line))
        self.episode.refresh_from_db()
        self.assertEqual(self.episode.transcript, VERBOSE["text"])
        self.assertEqual(self.episode.transcript_segments, EXPECTED)

    def test_batch_output_line_without_segments_keeps_text(self):
        line = json.dumps(
            {
                "custom_id": f"episode-{self.episode.id}",
                "response": {"status_code": 200, "body": {"text": "plain"}},
            }
        )
        self.assertTrue(ProcessingBatch._apply_result_line(line))
        self.episode.refresh_from_db()
        self.assertEqual(self.episode.transcript, "plain")
        self.assertIsNone(self.episode.transcript_segments)
