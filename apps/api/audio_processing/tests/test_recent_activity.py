"""Admin ordering by when processing finished or failed, and the 0037 status repair."""

from datetime import timedelta
from importlib import import_module
from unittest.mock import Mock, patch

from django.apps import apps
from django.contrib.auth import get_user_model
from django.urls import reverse
from django.utils import timezone

from audio_processing.models import Episode
from audio_processing.tests.test_admin_dashboard import INDEX, StatusTestCase, _Entry

Status = Episode.ProcessingStatus


class AdminActivityTestCase(StatusTestCase):
    def setUp(self):
        super().setUp()
        admin = get_user_model().objects.create_superuser(
            "admin", "admin@example.com", "pw"
        )
        self.client.force_login(admin)
        self.now = timezone.now()

    def ago(self, **kwargs):
        return self.now - timedelta(**kwargs)

    def recent(self):
        response = self.client.get(reverse("admin:index"))
        return [e.title for e in response.context["recent_activity"]]

    def failed_tab(self):
        url = reverse("admin:processing_queue")
        response = self.client.get(url, {"tab": "failed"})
        return [e.title for e in response.context["page"].object_list]


class RecentActivityTest(AdminActivityTestCase):
    def done(self, title, **kwargs):
        return self.episode(title, processing_status=Status.DONE, **kwargs)

    def failed(self, title, **kwargs):
        return self.episode(title, processing_status=Status.FAILED, **kwargs)

    @patch(INDEX, Mock(return_value=None))
    def test_feed_refresh_does_not_reorder(self):
        old = self.failed("old", processing_started_at=self.ago(days=40))
        self.done("new", processing_completed_at=self.ago(hours=1))
        entry = _Entry(
            title="old", enclosures=[{"href": old.raw_audio_url, "type": "audio/mpeg"}]
        )
        feed = Mock(entries=[entry], feed=Mock(spec=[]), transcript_links=None)
        before = old.updated_at

        with patch.object(type(self.podcast), "fetch_feed", return_value=feed):
            summary = self.podcast.process_feed()

        self.assertEqual(summary["existing"], 1)
        old.refresh_from_db()
        self.assertGreater(old.updated_at, before)
        self.assertEqual(self.recent(), ["new", "old"])

    def test_done_and_failed_interleave_by_finish_or_failure_time(self):
        self.done("done-3h", processing_completed_at=self.ago(hours=3))
        self.failed("failed-2h", processing_started_at=self.ago(hours=2))
        self.done(
            "done-1h",
            processing_queued_at=self.ago(days=9),
            processing_completed_at=self.ago(hours=1),
        )
        self.failed("failed-4h", processing_queued_at=self.ago(hours=4))

        self.assertEqual(
            self.recent(), ["done-1h", "failed-2h", "done-3h", "failed-4h"]
        )

    def test_retried_and_failed_sorts_by_the_retry(self):
        self.done("between", processing_completed_at=self.ago(days=1))
        self.failed(
            "retried",
            processing_completed_at=self.ago(days=60),
            processing_queued_at=self.ago(hours=2),
            processing_started_at=self.ago(hours=1),
        )

        self.assertEqual(self.recent(), ["retried", "between"])

    def test_retry_that_failed_before_starting_sorts_by_queue_time(self):
        self.done("between", processing_completed_at=self.ago(days=1))
        self.failed(
            "requeued",
            processing_started_at=self.ago(days=60),
            processing_queued_at=self.ago(hours=1),
        )

        self.assertEqual(self.recent(), ["requeued", "between"])

    def test_undated_rows_are_left_out(self):
        self.done("done-undated")
        self.failed("failed-undated")
        self.failed("failed-only-completed", processing_completed_at=self.ago(hours=1))
        self.done("dated", processing_completed_at=self.ago(days=30))

        self.assertEqual(self.recent(), ["dated"])

    def test_labels(self):
        self.done("d", processing_completed_at=self.ago(days=3))
        self.failed("f", processing_started_at=self.ago(days=5))

        response = self.client.get(reverse("admin:index"))

        self.assertContains(response, "Finished 3\xa0days ago")
        self.assertContains(response, "Last attempt 5\xa0days ago")

    def test_failed_tab_orders_by_last_attempt_with_undated_last(self):
        self.failed("undated")
        self.failed(
            "old",
            processing_started_at=self.ago(days=3),
            processing_completed_at=self.ago(minutes=1),
        )
        self.failed("new", processing_queued_at=self.ago(days=2))

        self.assertEqual(self.failed_tab(), ["new", "old", "undated"])
        response = self.client.get(reverse("admin:processing_queue"), {"tab": "failed"})
        self.assertContains(response, "<th>Last attempt</th>")
        self.assertContains(response, "2\xa0days ago")


class RepairMigrationTest(AdminActivityTestCase):
    def migrate(self):
        migration = import_module(
            "audio_processing.migrations.0037_mislabelled_failed_episodes"
        )
        migration.mark_complete_episodes_done(apps, None)

    def row(self, title, **kwargs):
        fields = {
            "processing_status": Status.FAILED,
            "transcript": "words",
            "summary": "short",
            "error": "No space left on device",
            **kwargs,
        }
        return self.episode(title, **fields)

    def assert_status(self, episode, status):
        episode.refresh_from_db()
        self.assertEqual(episode.processing_status, status, episode.title)

    def test_complete_undated_failure_becomes_done_and_nothing_else_changes(self):
        episode = self.row("complete")
        before = episode.updated_at

        with patch(INDEX) as index:
            self.migrate()

        index.assert_not_called()
        self.assert_status(episode, Status.DONE)
        self.assertEqual(episode.error, "No space left on device")
        self.assertEqual(episode.updated_at, before)
        self.assertIsNone(episode.processing_completed_at)

    def test_other_rows_are_left_alone(self):
        failed = [
            self.row("no-transcript", transcript=None),
            self.row("empty-transcript", transcript=""),
            self.row("no-summary", summary=None),
            self.row("empty-summary", summary=""),
            self.row("was-started", processing_started_at=self.ago(days=1)),
            self.row("was-queued", processing_queued_at=self.ago(days=1)),
        ]
        others = [
            self.row(status, processing_status=status)
            for status in (Status.IDLE, Status.QUEUED, Status.RUNNING)
        ]

        self.migrate()

        for episode in failed:
            self.assert_status(episode, Status.FAILED)
        for episode in others:
            self.assert_status(episode, episode.title)
