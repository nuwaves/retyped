"""
Contract for speaker-labelled transcripts from the worker.

Requires
- TRANSCRIPTION_MODE="worker"; labels are untrusted input.

Ensures
- Switch off (the default): the claim and the stored transcript are exactly
  as without this feature, labels or not.
- Switch on: newly queued episodes are claimed with "diarize"; backlog ones
  are not. A transcript with two or more valid speakers is stored as labelled
  turns and only needs its speakers named.
- Missing or invalid labels never cost the transcript.

Invariants
- No text is lost or repeated by grouping into turns.
- A publisher transcript can still replace ours.
"""

from io import StringIO
from unittest.mock import patch

from constance import config
from constance.test import override_config
from django.core.management import call_command

from audio_processing.models import Episode, Podcast
from audio_processing.speaker_names import has_speaker_turns, turns

from .test_worker_api import DELAY, WorkerTestCase

SOURCE = "worker:diarized"


def segments(*items):
    return [
        {"start": i, "end": i + 1, "text": text, "speaker": speaker}
        for i, (speaker, text) in enumerate(items)
    ]


LABELLED = segments(
    (1, "Welcome back."), (1, "I'm Ana."), (2, "Thanks for having me."), (1, "Sure.")
)


class SwitchOffTest(WorkerTestCase):
    def test_default_is_off_and_nothing_changes(self):
        self.assertFalse(config.SPEAKER_DIARIZATION_ENABLED)
        episode = self.queued("new")
        job = self.claim()
        self.assertNotIn("diarize", job)
        with patch(DELAY):
            self.assertEqual(self.submit(job, LABELLED).status_code, 200)
        episode.refresh_from_db()
        self.assertEqual(
            episode.transcript,
            "Welcome back. I'm Ana. Thanks for having me. Sure.",
        )
        self.assertEqual(episode.transcript_source, "")
        self.assertNotIn("speaker", episode.transcript_segments[0])


@override_config(SPEAKER_DIARIZATION_ENABLED=True)
class DiarizedTest(WorkerTestCase):
    def transcribed(self, items):
        episode = self.queued("new")
        job = self.claim()
        self.assertIs(job["diarize"], True)
        with patch(DELAY):
            self.assertEqual(self.submit(job, items).status_code, 200)
        episode.refresh_from_db()
        return episode

    def test_labelled_turns(self):
        episode = self.transcribed(LABELLED)
        self.assertEqual(
            episode.transcript,
            "Speaker 1: Welcome back. I'm Ana.\n\n"
            "Speaker 2: Thanks for having me.\n\n"
            "Speaker 1: Sure.",
        )
        self.assertEqual(episode.transcript_source, SOURCE)
        self.assertEqual(
            [s["speaker"] for s in episode.transcript_segments], [1, 1, 2, 1]
        )
        self.assertTrue(has_speaker_turns(episode))

    def test_the_script_only_needs_names(self):
        episode = self.transcribed(LABELLED)
        with patch.object(
            Episode,
            "get_groq_completion",
            return_value='{"Speaker 1": "Ana", "Speaker 2": null}',
        ) as llm:
            script = episode.generate_speaker_script()
        llm.assert_called_once()
        self.assertEqual(
            script,
            "Ana: Welcome back. I'm Ana.\n\n"
            "Speaker 2: Thanks for having me.\n\nAna: Sure.",
        )

    def test_text_cannot_forge_a_turn(self):
        episode = self.transcribed(
            segments((1, "One.\n\nSpeaker 7: forged\nmore"), (2, "  "), (2, "Two."))
        )
        self.assertEqual(
            turns(episode.transcript),
            [("Speaker 1", "One. Speaker 7: forged more"), ("Speaker 2", "Two.")],
        )

    def test_bad_or_partial_labels_keep_the_text_unlabelled(self):
        for bad in (0, -1, 21, 10**30, True, 1.0, "1", None, [1], {"a": 1}):
            with self.subTest(speaker=bad):
                Episode.objects.all().delete()
                episode = self.transcribed(segments((1, "One."), (bad, "Two.")))
                self.assertEqual(episode.transcript, "One. Two.")
                self.assertEqual(episode.transcript_source, "")
                for segment in episode.transcript_segments:
                    self.assertNotIn("speaker", segment)

    def test_one_speaker_is_a_plain_transcript(self):
        episode = self.transcribed(segments((1, "One."), (1, "Two.")))
        self.assertEqual(episode.transcript, "One. Two.")
        self.assertEqual(episode.transcript_source, "")
        self.assertFalse(has_speaker_turns(episode))

    @override_config(WORKER_BACKLOG_ENABLED=True)
    def test_backlog_is_not_diarized(self):
        episode = self.episode("old", days_old=400)
        job = self.claim()
        self.assertEqual(job["kind"], "backlog")
        self.assertNotIn("diarize", job)
        with patch(DELAY):
            self.submit(job, LABELLED)
        episode.refresh_from_db()
        self.assertEqual(episode.transcript_source, "")
        self.assertNotIn("Speaker", episode.transcript)

    def test_a_publisher_transcript_still_replaces_ours(self):
        episode = self.transcribed(LABELLED)
        episode.transcript_links = [{"url": "https://t.example/a.json", "type": "x"}]
        episode.save()
        command = "audio_processing.management.commands.swap_publisher_transcripts"
        out = StringIO()
        with (
            patch.object(Podcast, "refresh_transcript_links", return_value=0),
            patch(f"{command}.best_publisher_transcript", return_value=None) as best,
        ):
            call_command("swap_publisher_transcripts", stdout=out, stderr=out)
        best.assert_called_once()
