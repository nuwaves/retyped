"""
Contract for transcription by an outside worker (TRANSCRIPTION_MODE="worker").

Requires
- The worker calls four endpoints under /api/v1/worker/ with
  "Authorization: Bearer <WORKER_API_TOKEN>".

Ensures
- Mode other than "worker": queueing and the Groq batch run behave as before,
  and claim hands out nothing.
- Order: user requests, then newly queued episodes (newest release first), then,
  only if none of those is claimable and the backlog is on, the backlog
  (newest first; paused podcasts only with their own switch).
- Publisher transcripts come first and the publisher wait is respected.
- A new episode mt1 has not finished in time, or that used up its attempts,
  goes to Groq exactly once.
- Submit is idempotent for the lease that made it.

Invariants
- At most one live lease per episode.
- A replaced or withdrawn lease never writes; an existing transcript is never
  overwritten by a worker, a late Groq result or a publisher fetched meanwhile.
- A workflow the broker didn't take stays marked and is published again.
- A lease still being renewed at the fallback time gets
  WORKER_FALLBACK_LEASE_GRACE_HOURS more, and no longer.
- Audio links signed for the worker expire after about two hours.
- A backlog episode never reaches Groq.
- Without the token (or with none configured) nothing is read or written, and
  the token opens nothing else.
- With the backlog LLM switch off a backlog transcript starts no LLM step and
  no S3 upload.
"""

import json
import threading
from datetime import timedelta
from unittest.mock import Mock, patch

from constance.test import override_config
from django.db import connections
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone

from audio_processing import worker_queue
from audio_processing.models import (
    Episode,
    Podcast,
    ProcessingBatch,
    TranscriptionJob,
)
from audio_processing.tasks.episode_tasks import (
    backfill_topics_for_recent_episodes,
)
from audio_processing.transcript_manager import (
    PublisherTranscript,
    find_publisher_transcripts,
)
from audio_processing.utils.storage import audio_download_url

# shared_task resolves per thread, so threads need the class patched.
THREAD_DELAY = "celery.app.task.Task.delay"
FETCH = "audio_processing.worker_queue.best_publisher_transcript"
HOURLY_FETCH = "audio_processing.transcript_manager.best_publisher_transcript"
INDEX = "audio_processing.models.Episode.index_to_search"

Status = Episode.ProcessingStatus
TOKEN = "t" * 40
DELAY = "audio_processing.tasks.episode_tasks.process_complete_workflow.delay"
POST = "audio_processing.models.processing_batch.requests.post"
UPLOAD = "audio_processing.models.Episode.upload_audio_to_s3"
SEGMENTS = [
    {"start": 0, "end": 4.256, "text": " Hello there. "},
    {"start": 4.256, "end": 9, "text": "Second part."},
]
PENDING = "worker pending"
UNPUBLISHED = "publish pending"
LINKS = [{"url": "https://cdn.example/a.vtt", "type": "text/vtt"}]
PUBLISHER = PublisherTranscript(
    text="publisher words",
    format="vtt",
    url="https://cdn.example/a.vtt",
    has_speakers=False,
    end_seconds=None,
    words=2,
)


def groq_responses():
    upload, created = Mock(), Mock()
    upload.json.return_value = {"id": "file_1"}
    created.json.return_value = {"id": "batch_1"}
    return [upload, created]


class Helpers:
    def make_podcast(self, name="Show", **kwargs):
        return Podcast.objects.create(
            name=name, url=f"https://{name.lower()}.example/rss", **kwargs
        )

    def episode(self, title, days_old=0, podcast=None, **kwargs):
        return Episode.objects.create(
            title=title,
            podcast=podcast or self.podcast,
            raw_audio_url=f"https://cdn.example/{title}.mp3",
            release_date=timezone.now() - timedelta(days=days_old),
            **kwargs,
        )

    def publisher_history(self):
        """An earlier episode showing the podcast publishes transcripts."""
        self.episode(
            "earlier",
            days_old=10,
            transcript="x",
            transcript_links=[{"url": "https://cdn.example/e.vtt", "type": "text/vtt"}],
        )

    def queued(self, title, days_old=0, realtime=False, **kwargs):
        episode = self.episode(title, days_old, **kwargs)
        self.assertTrue(episode.queue_processing(realtime=realtime))
        return episode

    def post(self, path, body=None, token=TOKEN, raw=None):
        headers = {}
        if token is not None:
            headers["HTTP_AUTHORIZATION"] = f"Bearer {token}"
        data = raw if raw is not None else json.dumps(body or {})
        return self.client.post(
            f"/api/v1/worker/{path}",
            data=data,
            content_type="application/json",
            **headers,
        )

    def claim(self):
        response = self.post("claim", {"worker": "mt1"})
        self.assertIn(response.status_code, (200, 204), response.content)
        return response.json() if response.status_code == 200 else None

    def submit(self, job, segments=None, lease_id=None):
        return self.post(
            f"jobs/{job['job_id']}/transcript",
            {
                "lease_id": lease_id or job["lease_id"],
                "segments": segments or SEGMENTS,
                "model": "nano",
            },
        )

    def failure(self, job, release=False):
        return self.post(
            f"jobs/{job['job_id']}/failure",
            {"lease_id": job["lease_id"], "error": "boom", "release": release},
        )

    def expire_lease(self, job):
        TranscriptionJob.objects.filter(pk=job["job_id"]).update(
            lease_expires_at=timezone.now() - timedelta(seconds=1)
        )

    def age_wait(self, episode, hours):
        TranscriptionJob.objects.filter(episode=episode).update(
            eligible_at=timezone.now() - timedelta(hours=hours)
        )

    def run_batches(self):
        with self.captureOnCommitCallbacks(execute=True):
            return ProcessingBatch.run_transcription_batches()


@override_settings(WORKER_API_TOKEN=TOKEN, GROQ_API_KEY="test-key")
@override_config(TRANSCRIPTION_MODE="worker")
class WorkerTestCase(Helpers, TestCase):
    def setUp(self):
        self.podcast = self.make_podcast()


class ModeOffTest(Helpers, TestCase):
    def setUp(self):
        self.podcast = self.make_podcast()

    @override_settings(WORKER_API_TOKEN=TOKEN, GROQ_API_KEY="test-key")
    @patch(DELAY)
    def test_batch_mode_is_unchanged(self, delay):
        episode = self.queued("a")
        episode.refresh_from_db()
        self.assertEqual(episode.processing_step, Episode.BATCH_PENDING_STEP)
        self.assertIsNone(self.claim())
        with (
            patch(POST, side_effect=groq_responses()) as post,
            patch.object(ProcessingBatch, "process_pending_batches", return_value=[]),
        ):
            self.run_batches()
        self.assertEqual(post.call_count, 2)
        self.assertFalse(TranscriptionJob.objects.exists())
        delay.assert_not_called()

    @override_config(TRANSCRIPTION_MODE="realtime")
    @patch(DELAY)
    def test_realtime_mode_is_unchanged(self, delay):
        episode = self.queued("a")
        delay.assert_called_once_with(episode.id)
        self.assertFalse(TranscriptionJob.objects.exists())


class AuthTest(WorkerTestCase):
    PATHS = ("claim", "jobs/1/renew", "jobs/1/transcript", "jobs/1/failure")

    def test_unset_or_short_token_hides_the_endpoints(self):
        for token in ("", "short"):
            with override_settings(WORKER_API_TOKEN=token):
                for path in self.PATHS:
                    self.assertEqual(self.post(path, token=token).status_code, 404)

    def test_missing_or_wrong_token(self):
        self.queued("a")
        for token in (None, "", "x" * 40, TOKEN + "x", "é" * 40):
            for path in self.PATHS:
                self.assertEqual(self.post(path, token=token).status_code, 401)
        self.assertFalse(TranscriptionJob.objects.filter(state="leased").exists())

    def test_token_opens_nothing_else(self):
        response = self.client.get(
            "/api/v1/feed/episodes/", HTTP_AUTHORIZATION=f"Bearer {TOKEN}"
        )
        self.assertIn(response.status_code, (401, 403))

    def test_only_post(self):
        response = self.client.get(
            "/api/v1/worker/claim", HTTP_AUTHORIZATION=f"Bearer {TOKEN}"
        )
        self.assertEqual(response.status_code, 405)


@patch(DELAY)
class PriorityTest(WorkerTestCase):
    def test_queueing_waits_for_the_worker(self, delay):
        episode = self.queued("a")
        episode.refresh_from_db()
        self.assertEqual(episode.processing_status, Status.QUEUED)
        self.assertEqual(episode.processing_step, PENDING)
        delay.assert_not_called()

    @override_config(WORKER_BACKLOG_ENABLED=True)
    def test_user_requests_then_new_then_backlog_newest_first(self, delay):
        old = self.episode("old", days_old=30)
        older = self.episode("older", days_old=60)
        new = self.queued("new")
        newish = self.queued("newish", days_old=1)
        requested = self.queued("requested", days_old=90, realtime=True)
        order = [self.claim()["episode_id"] for _ in range(5)]
        self.assertEqual(order, [e.id for e in (requested, new, newish, old, older)])
        self.assertIsNone(self.claim())

    def test_backlog_is_off_by_default(self, delay):
        self.episode("old", days_old=30)
        self.assertIsNone(self.claim())

    @override_config(WORKER_BACKLOG_ENABLED=True)
    def test_backlog_skips_paused_recent_transcribed_and_queued(self, delay):
        paused = self.make_podcast("Paused", is_active=False)
        in_paused = self.episode("paused", days_old=30, podcast=paused)
        self.episode("recent", days_old=1)
        self.episode("has-text", days_old=30, transcript="hi")
        self.episode("running", days_old=30, processing_status=Status.RUNNING)
        self.assertIsNone(self.claim())
        with override_config(WORKER_BACKLOG_PAUSED_PODCASTS=True):
            self.assertEqual(self.claim()["episode_id"], in_paused.id)

    def test_publisher_wait_is_respected(self, delay):
        self.publisher_history()
        episode = self.queued("a")
        self.assertIsNone(self.claim())
        Episode.objects.filter(pk=episode.pk).update(
            release_date=timezone.now() - timedelta(hours=13)
        )
        self.assertEqual(self.claim()["episode_id"], episode.id)

    def test_unchecked_publisher_links_go_first(self, delay):
        links = [{"url": "https://cdn.example/t.vtt", "type": "text/vtt"}]
        episode = self.queued("a", transcript_links=links)
        self.assertIsNone(self.claim())
        with patch(
            "audio_processing.transcript_manager.fetch_transcript", return_value=None
        ):
            self.run_batches()
        self.assertEqual(self.claim()["episode_id"], episode.id)

    def test_claim_response(self, delay):
        episode = self.queued("a", duration=timedelta(seconds=90))
        job = self.claim()
        self.assertEqual(job["episode_id"], episode.id)
        self.assertEqual(job["audio_url"], episode.raw_audio_url)
        self.assertEqual(job["duration_seconds"], 90)
        self.assertEqual(job["kind"], "queued")
        self.assertTrue(job["lease_id"])


@patch(DELAY)
class LeaseTest(WorkerTestCase):
    def test_submit_saves_and_resumes_once(self, delay):
        episode = self.queued("a")
        job = self.claim()
        with self.captureOnCommitCallbacks(execute=True):
            first = self.submit(job)
            second = self.submit(job)
        self.assertEqual(first.json(), {"status": "accepted"})
        self.assertEqual(second.json(), {"status": "duplicate"})
        delay.assert_called_once_with(episode.id)
        episode.refresh_from_db()
        self.assertEqual(episode.transcript, "Hello there. Second part.")
        self.assertEqual(
            episode.transcript_segments,
            [
                {"start": 0, "end": 4.26, "text": "Hello there."},
                {"start": 4.26, "end": 9, "text": "Second part."},
            ],
        )
        self.assertFalse(episode.transcript_source)
        self.assertEqual(episode.processing_step, "")

    def test_expired_lease_is_reclaimed_and_the_old_one_is_stale(self, delay):
        self.queued("a")
        old = self.claim()
        self.assertIsNone(self.claim())
        self.expire_lease(old)
        new = self.claim()
        self.assertNotEqual(old["lease_id"], new["lease_id"])
        self.assertEqual(self.submit(old).status_code, 409)
        self.assertEqual(self.failure(old).status_code, 409)
        renew = self.post(f"jobs/{old['job_id']}/renew", {"lease_id": old["lease_id"]})
        self.assertEqual(renew.status_code, 409)
        self.assertEqual(self.submit(new).status_code, 200)

    def test_renew_extends(self, delay):
        self.queued("a")
        job = self.claim()
        self.expire_lease(job)
        renew = self.post(f"jobs/{job['job_id']}/renew", {"lease_id": job["lease_id"]})
        self.assertEqual(renew.status_code, 200)
        self.assertIsNone(self.claim())

    def test_requeue_does_not_take_a_live_lease_away(self, delay):
        episode = self.queued("a")
        job = self.claim()
        episode.queue_processing(force=True)
        self.assertIsNone(self.claim())
        self.assertEqual(self.submit(job).status_code, 200)

    def test_release_keeps_the_attempt(self, delay):
        self.queued("a")
        for _ in range(5):
            job = self.claim()
            self.assertEqual(
                self.failure(job, release=True).json()["status"], "released"
            )

    def test_existing_transcript_is_not_overwritten(self, delay):
        episode = self.queued("a")
        job = self.claim()
        Episode.objects.filter(pk=episode.pk).update(transcript="from elsewhere")
        self.assertEqual(self.submit(job).status_code, 409)
        episode.refresh_from_db()
        self.assertEqual(episode.transcript, "from elsewhere")

    def test_late_groq_result_does_not_replace_the_worker(self, delay):
        episode = self.queued("a")
        batch = ProcessingBatch.objects.create(episode_ids=[episode.id])
        job = self.claim()
        self.assertEqual(self.submit(job).status_code, 200)
        line = {
            "custom_id": f"episode-{episode.id}",
            "response": {"status_code": 200, "body": {"text": "groq"}},
        }
        self.assertFalse(batch._apply_result_line(json.dumps(line), batch.created_at))
        episode.refresh_from_db()
        self.assertEqual(episode.transcript, "Hello there. Second part.")


@patch(DELAY)
class FallbackTest(WorkerTestCase):
    def assert_sent_to_groq_once(self, episode, job=None):
        with (
            patch(POST, side_effect=groq_responses()) as post,
            patch.object(ProcessingBatch, "process_pending_batches", return_value=[]),
        ):
            self.run_batches()
        self.assertEqual(post.call_count, 2)
        episode.refresh_from_db()
        self.assertEqual(episode.processing_step, Episode.BATCH_SUBMITTED_STEP)
        with (
            patch(POST) as again,
            patch.object(ProcessingBatch, "process_pending_batches", return_value=[]),
        ):
            self.run_batches()
        again.assert_not_called()
        self.assertEqual(ProcessingBatch.objects.count(), 1)
        self.assertIsNone(self.claim())
        if job:
            self.assertEqual(self.submit(job).status_code, 409)

    def test_after_the_configured_hours(self, delay):
        episode = self.queued("a")
        with patch(POST) as post:
            self.run_batches()
        post.assert_not_called()
        job = self.claim()
        self.age_wait(episode, 5)
        with patch(POST) as post:
            self.run_batches()
        post.assert_not_called()
        self.age_wait(episode, 8.5)
        self.assert_sent_to_groq_once(episode, job)

    def test_after_the_attempts_run_out(self, delay):
        episode = self.queued("a")
        statuses = []
        for _ in range(3):
            TranscriptionJob.objects.update(not_before=None)
            statuses.append(self.failure(self.claim()).json()["status"])
        self.assertEqual(statuses, ["retry", "retry", "fallback"])
        self.assert_sent_to_groq_once(episode)

    def test_after_the_last_lease_expires(self, delay):
        episode = self.queued("a")
        for _ in range(3):
            job = self.claim()
            self.expire_lease(job)
        self.assertIsNone(self.claim())
        self.assert_sent_to_groq_once(episode, job)

    def test_failed_attempt_backs_off(self, delay):
        self.queued("a")
        self.failure(self.claim())
        self.assertIsNone(self.claim())

    @override_config(WORKER_GROQ_FALLBACK_HOURS=0)
    def test_time_fallback_can_be_switched_off(self, delay):
        episode = self.queued("a")
        self.run_batches()
        self.age_wait(episode, 1000)
        with patch(POST) as post:
            self.run_batches()
        post.assert_not_called()

    def test_publisher_wait_does_not_count(self, delay):
        self.publisher_history()
        episode = self.queued("a")
        self.run_batches()
        self.assertIsNone(TranscriptionJob.objects.get(episode=episode).eligible_at)

    def test_user_request_falls_back_to_realtime_sooner(self, delay):
        episode = self.queued("a", realtime=True)
        self.run_batches()
        self.age_wait(episode, 2)
        self.run_batches()
        self.run_batches()
        delay.assert_called_once_with(episode.id)
        episode.refresh_from_db()
        self.assertEqual(episode.processing_step, "")
        self.assertIsNone(self.claim())

    def test_switching_the_mode_back_hands_waiting_episodes_to_batch(self, delay):
        episode = self.queued("a")
        job = self.claim()
        with override_config(TRANSCRIPTION_MODE="batch"):
            self.assert_sent_to_groq_once(episode, job)


@override_config(WORKER_BACKLOG_ENABLED=True)
@patch(UPLOAD)
@patch(DELAY)
class BacklogTest(WorkerTestCase):
    def test_never_reaches_groq(self, delay, upload):
        episode = self.episode("old", days_old=30)
        for _ in range(3):
            TranscriptionJob.objects.update(not_before=None)
            job = self.claim()
            self.failure(job)
        TranscriptionJob.objects.update(not_before=None)
        self.assertIsNone(self.claim())
        TranscriptionJob.objects.update(eligible_at=timezone.now() - timedelta(days=30))
        with patch(POST) as post:
            self.run_batches()
        post.assert_not_called()
        delay.assert_not_called()
        episode.refresh_from_db()
        self.assertEqual(episode.processing_status, Status.IDLE)

    def test_transcript_only_by_default(self, delay, upload):
        episode = self.episode("old", days_old=4)
        job = self.claim()
        self.assertEqual(job["kind"], "backlog")
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.submit(job).status_code, 200)
        episode.refresh_from_db()
        self.assertEqual(episode.transcript, "Hello there. Second part.")
        self.assertEqual(episode.processing_status, Status.IDLE)
        self.run_batches()
        with patch(
            "audio_processing.tasks.episode_tasks.tag_episode_with_topics.delay"
        ) as topics:
            backfill_topics_for_recent_episodes()
        topics.assert_not_called()
        delay.assert_not_called()
        upload.assert_not_called()

    @override_config(WORKER_BACKLOG_LLM_STEPS=True)
    def test_llm_steps_when_switched_on(self, delay, upload):
        episode = self.episode("old", days_old=30)
        job = self.claim()
        with self.captureOnCommitCallbacks(execute=True):
            self.submit(job)
        delay.assert_called_once_with(episode.id)
        episode.refresh_from_db()
        self.assertEqual(episode.processing_status, Status.QUEUED)


@patch(DELAY)
class PayloadTest(WorkerTestCase):
    def test_bad_payloads_are_refused_and_keep_the_lease(self, delay):
        episode = self.queued("a")
        job = self.claim()
        path = f"jobs/{job['job_id']}/transcript"
        lease = job["lease_id"]

        def seg(**kwargs):
            return [{"start": 0, "end": 1, "text": "a", **kwargs}]

        bad_segments = [
            None,
            [],
            "x",
            [1],
            seg(start=-1),
            seg(start=2),
            seg(start="0"),
            seg(start=True),
            seg(end=float("nan")),
            seg(end=float("inf")),
            seg(end=10**400),
            seg(end=90000),
            seg(text=5),
            seg(text="a" * 20001),
            seg(text="a\x00"),
            seg(text="\ud800"),
            seg(text="   "),
            seg(start=5, end=6) + seg(),
            seg() * 20001,
        ]
        for segments in bad_segments:
            response = self.post(path, {"lease_id": lease, "segments": segments})
            self.assertIn(response.status_code, (400, 413), str(segments)[:80])
        for raw in ("", "nope", "[]", "1", "[" * 100000, b"\xff\xfe"):
            self.assertEqual(self.post(path, raw=raw).status_code, 400)
        self.assertEqual(self.post(path, raw="x" * 2_100_000).status_code, 413)
        self.assertEqual(self.submit(job).status_code, 200)
        self.assertTrue(Episode.objects.get(pk=episode.pk).transcript)

    def test_speaker_labels_are_ignored(self, delay):
        episode = self.queued("a")
        job = self.claim()
        segments = [{"start": 0, "end": 1, "text": "hi", "speaker": "Ann"}]
        self.assertEqual(self.submit(job, segments).status_code, 200)
        episode.refresh_from_db()
        self.assertEqual(
            episode.transcript_segments, [{"start": 0, "end": 1, "text": "hi"}]
        )


class PublishTest(WorkerTestCase):
    """The broker being down must not strand an episode."""

    def step(self, episode):
        episode.refresh_from_db()
        return episode.processing_status, episode.processing_step

    def assert_retried_once(self, episode):
        self.assertEqual(self.step(episode), (Status.QUEUED, UNPUBLISHED))
        with patch(DELAY) as delay:
            self.run_batches()
            self.run_batches()
        delay.assert_called_once_with(episode.id)
        self.assertEqual(self.step(episode), (Status.QUEUED, ""))

    def test_broker_down_on_submit(self):
        episode = self.queued("a")
        job = self.claim()
        with patch(DELAY, side_effect=ConnectionError("down")):
            with self.captureOnCommitCallbacks(execute=True):
                self.assertEqual(self.submit(job).status_code, 200)
            # Still down at the next run: the marker stays.
            self.run_batches()
        self.assert_retried_once(episode)

    def test_broker_down_on_fallback(self):
        episode = self.queued("a", realtime=True)
        self.run_batches()
        self.age_wait(episode, 2)
        with patch(DELAY, side_effect=ConnectionError("down")):
            self.run_batches()
        self.assert_retried_once(episode)
        self.assertIsNone(self.claim())

    @patch(DELAY)
    def test_retried_with_the_mode_switched_off(self, delay):
        episode = self.queued("a")
        Episode.objects.filter(pk=episode.pk).update(processing_step=UNPUBLISHED)
        with override_config(TRANSCRIPTION_MODE="batch"):
            self.run_batches()
        delay.assert_called_once_with(episode.id)


@patch(INDEX)
@patch(DELAY)
class PublisherRaceTest(WorkerTestCase):
    def submit_during_fetch(self, job):
        def fetch(episode):
            with self.captureOnCommitCallbacks(execute=True):
                self.assertEqual(self.submit(job).status_code, 200)
            return PUBLISHER

        return fetch

    def assert_worker_won(self, episode, delay):
        episode.refresh_from_db()
        self.assertEqual(episode.transcript, "Hello there. Second part.")
        self.assertEqual(episode.transcript_source, "")
        delay.assert_called_once_with(episode.id)

    def test_upkeep_does_not_overwrite_a_submit(self, delay, index):
        episode = self.queued("a")
        job = self.claim()
        Episode.objects.filter(pk=episode.pk).update(transcript_links=LINKS)
        with patch(FETCH, self.submit_during_fetch(job)):
            self.run_batches()
        self.assert_worker_won(episode, delay)

    def test_hourly_job_does_not_overwrite_a_submit(self, delay, index):
        episode = self.queued("a")
        job = self.claim()
        Episode.objects.filter(pk=episode.pk).update(transcript_links=LINKS)
        with (
            patch(HOURLY_FETCH, self.submit_during_fetch(job)),
            patch.object(Podcast, "refresh_transcript_links", return_value=None),
        ):
            result = find_publisher_transcripts()
        self.assertEqual(result["transcripts_applied"], 0)
        self.assert_worker_won(episode, delay)

    def test_publisher_resume_survives_a_broker_outage(self, delay, index):
        episode = self.queued("a", transcript_links=LINKS)
        delay.side_effect = ConnectionError("down")
        with patch(FETCH, return_value=PUBLISHER):
            self.run_batches()
        episode.refresh_from_db()
        self.assertEqual(episode.processing_step, UNPUBLISHED)


@patch(DELAY)
class PublisherPoisonTest(WorkerTestCase):
    def test_one_bad_episode_does_not_stop_the_others(self, delay):
        bad = self.episode("bad", days_old=3, transcript_links=LINKS)
        good = self.episode("good", days_old=30, transcript_links=LINKS)

        def fetch(episode):
            if episode.pk == bad.pk:
                raise RuntimeError("boom")

        with override_config(WORKER_BACKLOG_ENABLED=True), patch(FETCH, fetch):
            self.run_batches()
        for episode in (bad, good):
            episode.refresh_from_db()
            self.assertIsNotNone(episode.publisher_transcript_checked_at)

    def test_a_queued_episode_that_raises_still_falls_back(self, delay):
        episode = self.queued("a", realtime=True, transcript_links=LINKS)
        with patch(FETCH, side_effect=RuntimeError("boom")):
            self.run_batches()
            self.age_wait(episode, 2)
            with self.captureOnCommitCallbacks(execute=True):
                self.run_batches()
        delay.assert_called_once_with(episode.id)


@patch(DELAY)
class LeaseGraceTest(WorkerTestCase):
    def overdue(self, hours):
        episode = self.queued("a", realtime=True)
        job = self.claim()
        self.age_wait(episode, hours)
        return episode, job

    def test_a_live_lease_may_finish(self, delay):
        episode, job = self.overdue(2)
        self.run_batches()
        delay.assert_not_called()
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.submit(job).status_code, 200)
        self.run_batches()
        delay.assert_called_once_with(episode.id)

    def test_but_only_up_to_the_cap(self, delay):
        episode, job = self.overdue(3.01)
        self.run_batches()
        delay.assert_called_once_with(episode.id)
        self.assertEqual(
            self.post(
                f"jobs/{job['job_id']}/renew", {"lease_id": job["lease_id"]}
            ).status_code,
            409,
        )
        self.assertEqual(self.submit(job).status_code, 409)

    @override_config(WORKER_FALLBACK_LEASE_GRACE_HOURS=0)
    def test_cap_is_a_setting(self, delay):
        episode, _ = self.overdue(1.01)
        self.run_batches()
        delay.assert_called_once_with(episode.id)

    def test_a_lapsed_lease_gets_no_grace(self, delay):
        episode, job = self.overdue(2)
        self.expire_lease(job)
        self.run_batches()
        delay.assert_called_once_with(episode.id)


@patch(INDEX)
@patch(DELAY)
class LateSubmitTest(WorkerTestCase):
    """A transcript resubmitted after its lease expired."""

    def test_accepted_while_nobody_else_has_the_job(self, delay, index):
        self.queued("a")
        job = self.claim()
        self.expire_lease(job)
        self.run_batches()
        self.assertEqual(self.submit(job).status_code, 200)

    def test_refused_once_claimed_again(self, delay, index):
        self.queued("a")
        job = self.claim()
        self.expire_lease(job)
        self.assertIsNotNone(self.claim())
        self.assertEqual(self.submit(job).status_code, 409)

    def test_refused_once_a_transcript_exists(self, delay, index):
        episode = self.queued("a")
        job = self.claim()
        self.expire_lease(job)
        Episode.objects.filter(pk=episode.pk).update(transcript="theirs")
        self.assertEqual(self.submit(job).status_code, 409)

    @override_config(WORKER_BACKLOG_ENABLED=True, WORKER_MAX_ATTEMPTS=1)
    def test_accepted_after_a_backlog_job_was_given_up_on_expiry(self, delay, index):
        episode = self.episode("old", days_old=30)
        job = self.claim()
        self.expire_lease(job)
        self.run_batches()
        self.assertEqual(
            TranscriptionJob.objects.get().state, TranscriptionJob.STATE_FAILED
        )
        self.assertEqual(self.submit(job).status_code, 200)
        episode.refresh_from_db()
        self.assertTrue(episode.transcript)


@patch(DELAY)
class AudioLinkTest(WorkerTestCase):
    @override_settings(
        AUDIO_CDN_URL="https://cdn.ours.example",
        AWS_S3_BUCKET="bucket",
        AWS_ACCESS_KEY_ID="key",
        AWS_SECRET_ACCESS_KEY="secret",
    )
    def test_worker_links_are_short_lived(self, delay):
        url = "https://cdn.ours.example/a.mp3"
        self.queued("a", s3_audio_url=url)
        self.assertIn("X-Amz-Expires=7200", self.claim()["audio_url"])
        self.assertIn("X-Amz-Expires=604800", audio_download_url(url))


class ConcurrentUpkeepTest(Helpers, TransactionTestCase):
    """Real threads against real row locks."""

    def setUp(self):
        self.podcast = self.make_podcast()

    def together(self, *calls):
        barrier = threading.Barrier(len(calls))
        errors = []

        def run(call):
            try:
                barrier.wait()
                call()
            except Exception as e:
                errors.append(e)
            finally:
                connections.close_all()

        threads = [threading.Thread(target=run, args=(c,)) for c in calls]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)
        self.assertEqual(errors, [])

    @override_config(TRANSCRIPTION_MODE="worker")
    @patch(INDEX)
    def test_submit_against_the_cap_starts_one_workflow(self, index):
        for i in range(15):
            with patch(THREAD_DELAY) as delay:
                episode = self.queued(f"r{i}", realtime=True)
                job = worker_queue.claim("w")
                self.age_wait(episode, 4)
                self.together(
                    lambda job=job: worker_queue.submit(
                        job["job_id"], job["lease_id"], SEGMENTS, "nano"
                    ),
                    worker_queue.maintain,
                    worker_queue.maintain,
                )
            delay.assert_called_once_with(episode.id)

    @override_config(TRANSCRIPTION_MODE="worker")
    def test_two_upkeep_runs_publish_once(self):
        for i in range(10):
            episode = self.episode(
                f"p{i}",
                processing_status=Status.QUEUED,
                processing_step=UNPUBLISHED,
            )
            with patch(THREAD_DELAY) as delay:
                self.together(worker_queue.maintain, worker_queue.maintain)
            delay.assert_called_once_with(episode.id)


@override_settings(WORKER_API_TOKEN=TOKEN)
@override_config(TRANSCRIPTION_MODE="worker")
class ConcurrentClaimTest(Helpers, TransactionTestCase):
    def setUp(self):
        self.podcast = self.make_podcast()

    def race(self, workers):
        from audio_processing import worker_queue

        barrier, results, errors = threading.Barrier(workers), [], []

        def run():
            try:
                barrier.wait(10)
                results.append(worker_queue.claim("w"))
            except Exception as e:  # surfaced below
                errors.append(e)
            finally:
                connections.close_all()

        threads = [threading.Thread(target=run) for _ in range(workers)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        self.assertEqual(errors, [])
        return [job for job in results if job]

    def test_one_job_goes_to_one_worker(self):
        for round_ in range(5):
            self.queued(f"a{round_}")
            self.assertEqual(len(self.race(4)), 1)

    def test_two_jobs_go_to_different_workers(self):
        self.queued("a")
        self.queued("b")
        ids = [job["episode_id"] for job in self.race(2)]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(len(ids), 2)
