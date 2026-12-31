"""The per-show Hosts field: storage, prompts, speaker naming and the label fix."""

import json
from io import StringIO
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import feedparser
from django.contrib import admin
from django.core.management import CommandError, call_command
from django.test import RequestFactory, SimpleTestCase, TestCase

from audio_processing import speaker_names as sn
from audio_processing.models import Episode, Podcast, Quote
from audio_processing.prompts import (
    get_speaker_names_prompt,
    get_speaker_transcript_prompt,
)

HOSTS_MARK = "Usual hosts of this show"


def make_podcast(name="Founders", hosts="", **fields):
    slug = name.lower().replace(" ", "-")
    return Podcast.objects.create(
        name=name, url=f"https://{slug}.example/rss", hosts=hosts, **fields
    )


def make_episode(podcast, script, title="Ep", **fields):
    slug = f"{podcast.slug}-{title.lower().replace(' ', '-')}"
    return Episode.objects.create(
        title=title,
        podcast=podcast,
        raw_audio_url=f"https://example.com/{slug}.mp3",
        transcript="words " * 20,
        script_transcript=script,
        **fields,
    )


class HostsFieldTest(TestCase):
    def test_blank_by_default(self):
        podcast = Podcast.objects.create(name="Pod", url="https://pod.example/rss")
        self.assertEqual(podcast.hosts, "")
        self.assertEqual(podcast.host_names, [])

    def test_whitespace_blanks_and_repeats_are_normalised(self):
        podcast = make_podcast(hosts="  David   Senra , ,\n Ada Lovelace,david senra,")
        podcast.refresh_from_db()
        self.assertEqual(podcast.hosts, "David Senra, Ada Lovelace")
        self.assertEqual(podcast.host_names, ["David Senra", "Ada Lovelace"])

    def test_only_separators_is_blank(self):
        podcast = make_podcast(hosts="  , \n ,  ")
        self.assertEqual(podcast.hosts, "")
        self.assertEqual(podcast.host_names, [])

    def test_generic_words_are_not_hosts(self):
        self.assertEqual(make_podcast(hosts="Host, Guest").host_names, [])

    def test_colon_is_rejected_by_validation(self):
        from django.core.exceptions import ValidationError

        podcast = make_podcast()
        podcast.hosts = "Host: David"
        with self.assertRaises(ValidationError) as raised:
            podcast.full_clean()
        self.assertIn("hosts", raised.exception.message_dict)

    def test_editable_in_admin(self):
        podcast = make_podcast()
        request = RequestFactory().get("/")
        request.user = SimpleNamespace(has_perm=lambda *a: True, is_superuser=True)
        model_admin = admin.site._registry.get(Podcast)
        if model_admin is None:
            from audio_processing.admin.podcast_admin import PodcastAdmin

            model_admin = PodcastAdmin(Podcast, admin.AdminSite())
        fields = [f for _, opts in model_admin.fieldsets for f in opts["fields"]]
        self.assertIn("hosts", fields)
        self.assertIn("hosts", model_admin.get_form(request, podcast).base_fields)


FEED = """<?xml version="1.0"?>
<rss version="2.0" xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd">
<channel><title>Founders</title><description>New description</description>
<itunes:author>Someone Else</itunes:author>
<item><title>One</title><guid>1</guid>
<enclosure url="https://example.com/1.mp3" type="audio/mpeg" length="1"/></item>
</channel></rss>"""


class FeedRefreshKeepsHostsTest(TestCase):
    def test_refresh_keeps_hosts(self):
        podcast = make_podcast(hosts="David Senra")
        with patch.object(Podcast, "_download_feed", return_value=FEED.encode()):
            podcast.process_feed()
        podcast.refresh_from_db()
        self.assertEqual(podcast.description, "New description")
        self.assertEqual(podcast.hosts, "David Senra")

    def test_hosts_set_while_a_refresh_runs_survive_it(self):
        stale = make_podcast()

        def download():
            # Staff save the hosts in admin while the feed is downloading.
            Podcast.objects.filter(pk=stale.pk).update(hosts="David Senra")
            return FEED.encode()

        with patch.object(Podcast, "_download_feed", side_effect=download):
            result = stale.process_feed()
        self.assertEqual(result["created"], 1)
        stale.refresh_from_db()
        self.assertEqual(stale.hosts, "David Senra")
        self.assertIsNotNone(stale.last_processed)
        self.assertEqual(stale.description, "New description")

    def test_update_from_feed_on_an_unsaved_podcast_still_saves(self):
        podcast = Podcast(url="https://new.example/rss")
        podcast.update_from_feed(feedparser.parse(FEED))
        self.assertIsNotNone(podcast.pk)
        self.assertEqual(podcast.name, "Founders")


class PromptTest(TestCase):
    def setUp(self):
        self.podcast = make_podcast(hosts="David Senra", description="A show")
        self.episode = make_episode(self.podcast, "", title="Jason Fried of 37signals")

    def prompts(self):
        return (
            get_speaker_transcript_prompt(self.episode),
            get_speaker_names_prompt(self.episode, "intro", {}),
        )

    def test_both_prompts_list_the_usual_hosts_with_cautions(self):
        for prompt in self.prompts():
            self.assertIn(f"{HOSTS_MARK}: David Senra", prompt)
            self.assertIn("guest host", prompt)
            self.assertIn("Never label a guest", prompt)

    def test_two_hosts(self):
        self.podcast.hosts = "Ben Gilbert, David Rosenthal"
        for prompt in self.prompts():
            self.assertIn(f"{HOSTS_MARK}: Ben Gilbert, David Rosenthal", prompt)

    def test_no_hosts_no_line(self):
        for hosts in ("", "   ", " , "):
            self.podcast.hosts = hosts
            for prompt in self.prompts():
                self.assertNotIn(HOSTS_MARK, prompt)

    def test_transcript_prompt_has_show_name_and_episode_title(self):
        self.podcast.hosts = ""
        prompt = get_speaker_transcript_prompt(self.episode)
        self.assertIn("Podcast: Founders", prompt)
        self.assertIn("Episode title: Jason Fried of 37signals", prompt)

    def test_every_part_of_a_long_transcript_has_the_hosts(self):
        prompt = get_speaker_transcript_prompt(
            self.episode, transcript="x", part=2, total_parts=3
        )
        self.assertIn(f"{HOSTS_MARK}: David Senra", prompt)


class HostEvidenceTest(SimpleTestCase):
    def test_listed_host_is_accepted_without_other_evidence(self):
        self.assertTrue(sn.mentioned("David Senra", "nothing", hosts=["David Senra"]))
        self.assertTrue(sn.mentioned("david  senra", "", hosts=["David Senra"]))

    def test_other_names_are_still_guarded(self):
        hosts = ["David Senra"]
        for name in ("John Senra", "David", "David Sacks", "Jason Fried"):
            self.assertFalse(sn.mentioned(name, "nothing", hosts=hosts), name)

    def test_parse_names_with_hosts(self):
        content = json.dumps(
            {"Speaker 1": "David Senra", "Speaker 2": "Invented Person"}
        )
        names = sn.parse_names(
            content,
            ["Speaker 1", "Speaker 2"],
            evidence="nothing",
            hosts=["David Senra"],
        )
        self.assertEqual(names, {"Speaker 1": "David Senra"})

    def name(self, hosts, reply, description=""):
        episode = SimpleNamespace(
            id=1,
            title="Ep",
            description=description,
            podcast=SimpleNamespace(
                name="Founders", description="", summary="", host_names=hosts
            ),
            transcript="Speaker 1: Welcome.\n\nSpeaker 2: Thanks.",
            get_groq_completion=MagicMock(return_value=json.dumps(reply)),
        )
        with patch.object(sn, "config", SimpleNamespace(SPEAKER_MODEL="m")):
            return sn.name_speakers(episode)

    def test_name_speakers_uses_the_listed_host(self):
        script = self.name(["David Senra"], {"Speaker 1": "David Senra"})
        self.assertEqual(script, "David Senra: Welcome.\n\nSpeaker 2: Thanks.")

    def test_hosts_line_is_not_evidence_for_a_namesake(self):
        script = self.name(["David Senra"], {"Speaker 2": "John Senra"})
        self.assertNotIn("John Senra", script)


class FixHostLabelsTest(TestCase):
    SCRIPT = (
        "Host: Welcome. The Host: of this story was kind.\n\n"
        "Jason Fried: Thanks, you're a great host.\nHost: stays at a line start.\n\n"
        "Host: Let's begin."
    )

    def setUp(self):
        self.show = make_podcast(hosts="David Senra")
        self.episode = make_episode(self.show, self.SCRIPT, title="Jason")
        self.quote = Quote.objects.create(
            episode=self.episode, text="A quote from the host", speaker="Host"
        )
        self.guest_quote = Quote.objects.create(
            episode=self.episode, text="A quote from the guest", speaker="Jason Fried"
        )

    def run_command(self, *args):
        out = StringIO()
        call_command("fix_host_labels", *args, stdout=out)
        return out.getvalue()

    def script(self, episode=None):
        episode = episode or self.episode
        episode.refresh_from_db()
        return episode.script_transcript

    def test_dry_run_is_the_default_and_writes_nothing(self):
        before = self.episode.updated_at
        out = self.run_command()
        for expected in ("Founders", "Jason", f"id={self.episode.id}", "turns=3"):
            self.assertIn(expected, out)
        self.assertIn("Dry run", out)
        self.assertEqual(self.script(), self.SCRIPT)
        self.assertEqual(self.episode.updated_at, before)
        self.quote.refresh_from_db()
        self.assertEqual(self.quote.speaker, "Host")

    def test_apply_changes_only_turn_labels_and_host_quotes(self):
        out = self.run_command("--apply")
        self.assertEqual(
            self.script(),
            "David Senra: Welcome. The Host: of this story was kind.\n\n"
            "Jason Fried: Thanks, you're a great host.\n"
            "David Senra: stays at a line start.\n\n"
            "David Senra: Let's begin.",
        )
        self.quote.refresh_from_db()
        self.guest_quote.refresh_from_db()
        self.assertEqual(self.quote.speaker, "David Senra")
        self.assertEqual(self.guest_quote.speaker, "Jason Fried")
        # Enough printed to undo it.
        self.assertIn('"Host" -> "David Senra"', out)
        self.assertIn(f"quote ids: {self.quote.id}", out)

    def test_second_apply_is_a_no_op(self):
        self.run_command("--apply")
        script = self.script()
        stamp = self.episode.updated_at
        out = self.run_command("--apply")
        self.assertIn("changed 0 episode(s)", out)
        self.assertEqual(self.script(), script)
        self.assertEqual(self.episode.updated_at, stamp)

    def test_saving_queues_no_paid_work(self):
        with (
            patch.object(Episode, "get_groq_completion") as llm,
            patch("celery.app.task.Task.apply_async") as queued,
        ):
            self.run_command("--apply")
        llm.assert_not_called()
        queued.assert_not_called()

    def test_bold_labels_keep_their_markup(self):
        episode = make_episode(
            self.show, "**Host:** One.\n\n**Host**: Two, **Host** said.", title="Bold"
        )
        self.run_command("--apply", "--episode", str(episode.id))
        self.assertEqual(
            self.script(episode),
            "**David Senra:** One.\n\n**David Senra**: Two, **Host** said.",
        )

    def assert_skipped(self, script, reason, title):
        episode = make_episode(self.show, script, title=title)
        quote = Quote.objects.create(
            episode=episode, text="Something was said here", speaker="Host"
        )
        out = self.run_command("--apply", "--episode", episode.slug)
        self.assertIn("SKIP", out)
        self.assertIn(reason, out)
        self.assertEqual(self.script(episode), script)
        quote.refresh_from_db()
        self.assertEqual(quote.speaker, "Host")

    def test_skips_when_the_host_name_is_already_a_label(self):
        self.assert_skipped(
            "Host: Hi.\n\nDavid Senra: Hello.", "already a label", "Named"
        )
        self.assert_skipped(
            "Host: Hi.\n\n**david senra:** Hello.", "already a label", "Named bold"
        )
        self.assert_skipped("Host: Hi.\n\nDavid: Hello.", "already a label", "First")

    def test_skips_labels_that_suggest_several_hosts(self):
        for label in ("Host 1", "Co-host", "Cohost", "Guest Host", "HOST"):
            self.assert_skipped(
                f"Host: Hi.\n\n{label}: Hello.", "several hosts", f"Many {label}"
            )

    def test_skips_shows_with_two_hosts(self):
        show = make_podcast("Acquired", hosts="Ben Gilbert, David Rosenthal")
        episode = make_episode(show, "Host: Hi.")
        out = self.run_command("--apply", "--podcast", show.slug)
        self.assertIn("2 hosts listed", out)
        self.assertEqual(self.script(episode), "Host: Hi.")

    def test_leaves_shows_with_no_hosts_alone(self):
        show = make_podcast("Unset", hosts="  ")
        episode = make_episode(show, "Host: Hi.")
        self.run_command("--apply")
        self.assertEqual(self.script(episode), "Host: Hi.")

    def test_skips_an_episode_being_processed(self):
        Episode.objects.filter(pk=self.episode.pk).update(processing_status="running")
        out = self.run_command("--apply")
        self.assertIn("being processed", out)
        self.assertEqual(self.script(), self.SCRIPT)

    def test_quote_only_episode_is_handled(self):
        episode = make_episode(self.show, "", title="Quote only")
        quote = Quote.objects.create(
            episode=episode, text="Something was said here", speaker="Host"
        )
        self.run_command("--apply", "--episode", str(episode.id))
        quote.refresh_from_db()
        self.assertEqual(quote.speaker, "David Senra")

    def test_filters(self):
        other = make_podcast("Other", hosts="Ada Lovelace")
        other_episode = make_episode(other, "Host: Hi.")
        self.run_command("--apply", "--podcast", other.slug)
        self.assertEqual(self.script(other_episode), "Ada Lovelace: Hi.")
        self.assertEqual(self.script(), self.SCRIPT)
        second = make_episode(self.show, "Host: Two.", title="Two")
        self.run_command("--apply", "--episode", str(second.id))
        self.assertEqual(self.script(second), "David Senra: Two.")
        self.assertEqual(self.script(), self.SCRIPT)

    def test_unknown_filter_is_an_error(self):
        for args in (("--episode", "nope"), ("--podcast", "nope")):
            with self.assertRaises(CommandError):
                self.run_command(*args)

    def test_unset_lists_shows_with_no_hosts_and_writes_nothing(self):
        unset = make_podcast("Unset")
        make_episode(unset, "Host: Hi.", title="One")
        episode = make_episode(unset, "**Host:** Hi.", title="Two")
        make_episode(unset, "Guest: a host: here.", title="Three")
        quiet = make_podcast("Quiet")
        make_episode(quiet, "Ada: Hi.")
        out = self.run_command("--unset")
        self.assertIn("Unset (unset): 2 episode(s)", out)
        self.assertNotIn("Quiet", out)
        self.assertNotIn("Founders", out)
        self.assertEqual(self.script(episode), "**Host:** Hi.")

    def test_unset_cannot_be_combined_with_apply(self):
        with self.assertRaises(CommandError):
            self.run_command("--unset", "--apply")
        self.assertEqual(self.script(), self.SCRIPT)
