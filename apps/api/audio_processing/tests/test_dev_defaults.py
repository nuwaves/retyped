from io import StringIO
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone

from audio_processing.management.commands import seed
from audio_processing.models import Episode, Podcast


def _create_admin():
    out = StringIO()
    seed.Command(stdout=out).create_admin_user()
    return out.getvalue(), User.objects.get(username="admin")


class SeedAdminPasswordTest(TestCase):
    @patch.dict("os.environ", {"SEED_ADMIN_PASSWORD": ""})
    def test_password_is_generated(self):
        output, user = _create_admin()
        password = output.split(" / ")[1].split()[0].split("\x1b")[0]
        self.assertGreaterEqual(len(password), 16)
        self.assertTrue(user.check_password(password))

    @patch.dict("os.environ", {"SEED_ADMIN_PASSWORD": "chosen-for-this-test"})
    def test_supplied_password_is_used_and_not_printed(self):
        output, user = _create_admin()
        self.assertTrue(user.check_password("chosen-for-this-test"))
        self.assertNotIn("chosen-for-this-test", output)


class TagSuggestionLogTest(TestCase):
    def test_transcript_is_not_logged(self):
        podcast = Podcast.objects.create(name="P", url="https://p.example/rss")
        episode = Episode.objects.create(
            title="ep",
            podcast=podcast,
            transcript="a very particular sentence " * 40,
            raw_audio_url="https://p.example/ep.mp3",
            release_date=timezone.now(),
        )
        with (
            patch.object(Episode, "_get_available_tags", return_value=["news"]),
            patch.object(Episode, "get_groq_completion", return_value=None),
            self.assertLogs("audio_processing", "INFO") as logs,
        ):
            episode.suggest_and_apply_tags()
        self.assertNotIn("very particular sentence", "\n".join(logs.output))
