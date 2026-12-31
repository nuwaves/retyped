"""The per-show Hosts field: storage, prompts, speaker naming and the label fix."""

import json
import re
from io import StringIO
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import feedparser
import tablib
from django.contrib import admin
from django.core.exceptions import ValidationError
from django.core.management import CommandError, call_command
from django.db import connection
from django.db.models import QuerySet
from django.test import RequestFactory, SimpleTestCase, TestCase
from django.test.utils import CaptureQueriesContext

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
        for expected in ("Founders", "Jason", f"id={self.episode.id}", "turns=2"):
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
            "Host: stays at a line start.\n\n"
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
        for label in ("Host 1", "Co-host", "Cohost", "Guest Host"):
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
        episode = make_episode(self.show, "David Senra: Hi.", title="Quote only")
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


class FixHostLabelsCautionTest(TestCase):
    """Anything less than certain is reported and left alone."""

    def setUp(self):
        self.show = make_podcast(hosts="David Senra")
        self.count = 0

    def episode(self, script, *speakers, show=None, **fields):
        self.count += 1
        episode = make_episode(
            show or self.show, script, title=f"C{self.count}", **fields
        )
        for speaker in speakers:
            Quote.objects.create(
                episode=episode, text="Something was said here", speaker=speaker
            )
        return episode

    def run_on(self, episode, *args):
        out = StringIO()
        call_command("fix_host_labels", "--episode", str(episode.id), *args, stdout=out)
        episode.refresh_from_db()
        speakers = list(episode.quotes.order_by("id").values_list("speaker", flat=True))
        return out.getvalue(), episode.script_transcript, speakers

    def assert_untouched(self, script, reason, *speakers, **fields):
        episode = self.episode(script, *speakers, **fields)
        out, after, quoted = self.run_on(episode, "--apply")
        self.assertIn("SKIP", out)
        self.assertIn(reason, out)
        self.assertEqual(after, script)
        self.assertEqual(quoted, list(speakers))

    def test_quote_only_needs_the_script_to_name_the_host(self):
        for script in (
            "Jane Doe: I'm filling in.\n\nBob Roe: Hi.",
            "",
            "Jane Doe: He said\nDavid Senra: was away.\n\nBob Roe: Hi.",
        ):
            self.assert_untouched(script, "doesn't name David Senra", "Host")

    def test_leftover_host_quote_is_fixed_when_the_script_names_the_host(self):
        script = "**David Senra:** Hi.\n\nDavid: Yo."
        episode = self.episode(script, "Host")
        out, after, quoted = self.run_on(episode, "--apply")
        self.assertIn("changed 1 episode(s)", out)
        self.assertEqual(after, script)
        self.assertEqual(quoted, ["David Senra"])

    def test_named_host_and_host_turns_together_are_ambiguous(self):
        self.assert_untouched(
            "David Senra: Hi.\n\nHost: More.", "already a label", "Host"
        )

    def test_dry_run_prints_the_exact_name(self):
        out, _, _ = self.run_on(self.episode("Host: Hi."))
        self.assertIn('"Host" -> "David Senra"', out)

    def test_an_entry_that_reads_as_several_people_is_refused(self):
        for hosts in ("Ben; David", "Ben & David", "Ben AND David", "Host: Ben"):
            # update() skips validation, as a shell edit would.
            Podcast.objects.filter(pk=self.show.pk).update(hosts=hosts)
            self.assert_untouched("Host: Hi.", "one person's name", "Host")

    def test_safe_variants_are_changed_where_a_paragraph_starts(self):
        for label, expected in (
            ("Host :", "David Senra:"),
            ("HOST:", "David Senra:"),
            ("host:", "David Senra:"),
            ("**HOST:**", "**David Senra:**"),
            ("\ufeffHost:", "\ufeffDavid Senra:"),
            ("\xa0Host:", "\xa0David Senra:"),
        ):
            episode = self.episode(f"{label} Hi.\r\n\r\nBob: Yo.")
            _, after, _ = self.run_on(episode, "--apply")
            self.assertEqual(after, f"{expected} Hi.\r\n\r\nBob: Yo.", label)

    def test_variants_elsewhere_skip_the_episode(self):
        self.assert_untouched(
            "Host: Hi.\n\nBob: The list\nhost: example.com", "unrecognised"
        )

    def test_other_formats_are_reported_not_rewritten(self):
        for label in (
            "- Host:",
            "[00:01] Host:",
            "00:01 Host:",
            "*Host:*",
            "__Host:__",
            "**Host** :",
            "Host (David):",
            "> Host:",
            "### Host:",
            "The Host:",
            "Host\uff1a",
        ):
            self.assert_untouched(f"{label} Hi.", "unrecognised Host labels")
            self.assert_untouched(
                f"Host: Hi.\n\n{label} Again.", "unrecognised Host labels", "Host"
            )

    def test_long_runs_of_markup_do_not_stall_the_scan(self):
        rule = "-*_ " * 500
        episode = self.episode(f"Host: Hi.\n\n{rule}\n\n{'*' * 2000}")
        _, after, _ = self.run_on(episode, "--apply")
        self.assertTrue(after.startswith("David Senra: Hi."))

    def test_other_quote_speakers_are_reported_not_rewritten(self):
        odd = ("host", "Host ", "The Host", "**Host**")
        for speaker in odd:
            self.assert_untouched("David Senra: Hi.", "quote speaker", speaker)
        episode = self.episode("Host: Hi.", "Host", *odd)
        out, after, quoted = self.run_on(episode, "--apply")
        self.assertEqual(after, "David Senra: Hi.")
        self.assertEqual(quoted, ["David Senra", *odd])
        for speaker in odd:
            self.assertIn(f"quote speaker: {speaker!r}", out)

    def test_another_form_of_the_name_skips_the_episode(self):
        for label in (
            "Dr. David Senra",
            "David S.",
            "D. Senra",
            "Mr Senra",
            "__David Senra__",
            "[00:01] David Senra",
            "David Senra (Founders)",
            "David Heinemeier Hansson",
        ):
            self.assert_untouched(
                f"Host: Hi.\n\n{label}: Yo.", "already a label", "Host"
            )

    def test_a_host_line_inside_a_turn_is_left_alone(self):
        episode = self.episode(
            "Guest: The header is\nHost: example.com\n\nHost: Right."
        )
        out, after, _ = self.run_on(episode, "--apply")
        self.assertEqual(
            after,
            "Guest: The header is\nHost: example.com\n\nDavid Senra: Right.",
        )
        self.assertIn("inside a turn: line 2: Host: example.com", out)
        self.assert_untouched(
            "Guest: A.\n\nBob: The header is\nHost: example.com",
            "only appears inside a turn",
        )

    def test_a_script_with_one_turn_per_line(self):
        episode = self.episode("Host: Hi.\nBob: Yo.\nHost: Bye.")
        _, after, _ = self.run_on(episode, "--apply")
        self.assertEqual(after, "David Senra: Hi.\nBob: Yo.\nDavid Senra: Bye.")

    def test_publisher_turns_are_always_paragraphs(self):
        episode = self.episode(
            "Host: a\nHost: b\nHost: c\n\nBob: d",
            transcript_source="publisher:text/plain",
        )
        Episode.objects.filter(pk=episode.pk).update(
            transcript="Speaker 1: a\n\nSpeaker 2: b"
        )
        _, after, _ = self.run_on(episode, "--apply")
        self.assertEqual(after, "David Senra: a\nHost: b\nHost: c\n\nBob: d")

    def test_show_prints_the_start_of_each_changed_line(self):
        episode = self.episode("Host: one two three four five six seven eight nine")
        out, _, _ = self.run_on(episode, "--show")
        self.assertIn("line 1: Host: one two three four five six seven ...", out)
        self.assertNotIn("line 1:", self.run_on(episode)[0])


class FixHostLabelsWriteTest(TestCase):
    def setUp(self):
        show = make_podcast(hosts="David Senra")
        self.episode = make_episode(show, "Host: Hi.")
        self.quote = Quote.objects.create(
            episode=self.episode, text="Something was said here", speaker="Host"
        )

    def run_queries(self, *args):
        with CaptureQueriesContext(connection) as captured:
            call_command("fix_host_labels", *args, stdout=StringIO())
        return [query["sql"] for query in captured.captured_queries]

    def test_apply_locks_the_episode_row_and_dry_run_does_not(self):
        self.assertFalse([q for q in self.run_queries() if "FOR UPDATE" in q])
        locks = [q for q in self.run_queries("--apply") if "FOR UPDATE" in q]
        self.assertEqual(len(locks), 1)
        self.assertIn('FOR UPDATE OF "audio_processing_episode"', locks[0])

    def test_only_the_script_and_timestamp_are_written(self):
        [update] = [
            q
            for q in self.run_queries("--apply")
            if q.startswith('UPDATE "audio_processing_episode"')
        ]
        columns = re.findall(r'"(\w+)" = ', update.split(" WHERE ")[0])
        self.assertEqual(sorted(columns), ["script_transcript", "updated_at"])

    def test_a_failed_quote_update_rolls_the_script_back(self):
        with (
            patch.object(QuerySet, "update", side_effect=RuntimeError("boom")),
            self.assertRaises(RuntimeError),
        ):
            call_command("fix_host_labels", "--apply", stdout=StringIO())
        self.episode.refresh_from_db()
        self.assertEqual(self.episode.script_transcript, "Host: Hi.")


class HostsValidationTest(TestCase):
    def test_several_people_in_one_entry_are_rejected(self):
        for hosts in ("Ben; David", "Ben & David", "Ben and David", "Ben\nAND David"):
            podcast = Podcast(name="P", url="https://p.example/rss", hosts=hosts)
            with self.assertRaises(ValidationError) as caught:
                podcast.full_clean()
            self.assertIn("one person each", str(caught.exception), hosts)
        Podcast(
            name="P", url="https://p.example/rss", hosts="Andy Anderson, Sandra"
        ).full_clean()

    def test_length_is_checked_after_normalising(self):
        podcast = make_podcast()
        podcast.hosts = ",".join(
            f"{i:02x}" for i in range(166)
        )  # 497 typed, 662 stored
        with self.assertRaises(ValidationError) as caught:
            podcast.full_clean()
        self.assertIn("hosts", caught.exception.message_dict)

    def test_the_database_defaults_to_blank(self):
        # Old code, after a rollback, inserts without naming the column.
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT column_default FROM information_schema.columns WHERE "
                "table_name = 'audio_processing_podcast' AND column_name = 'hosts'"
            )
            self.assertIn("''", cursor.fetchone()[0])

    def import_hosts(self, podcast, hosts):
        request = RequestFactory().get("/")
        model_admin = admin.site._registry[Podcast]
        resource = model_admin.get_import_resource_classes(request)[0]()
        data = tablib.Dataset(headers=["id", "name", "url", "slug", "hosts"])
        data.append([podcast.id, podcast.name, podcast.url, podcast.slug, hosts])
        result = resource.import_data(data, dry_run=False)
        podcast.refresh_from_db()
        return result

    def test_admin_import_validates_hosts(self):
        podcast = make_podcast(hosts="Ada Lovelace")
        for hosts in ("Host: X", "Ben & David"):
            result = self.import_hosts(podcast, hosts)
            self.assertTrue(result.has_validation_errors(), hosts)
            self.assertEqual(podcast.hosts, "Ada Lovelace")
        self.assertFalse(
            self.import_hosts(podcast, "David Senra").has_validation_errors()
        )
        self.assertEqual(podcast.hosts, "David Senra")


class QuotePromptHostsTest(TestCase):
    def extract(self, hosts):
        episode = make_episode(make_podcast(hosts=hosts), "")
        with patch.object(Episode, "get_groq_completion", return_value="") as llm:
            episode.extract_quotes()
        return llm.call_args.args[0]

    def test_quote_extraction_is_told_the_hosts(self):
        prompt = self.extract("David Senra")
        self.assertIn(f"{HOSTS_MARK}: David Senra", prompt)
        self.assertIn("guest host", prompt)

    def test_no_hosts_no_line(self):
        self.assertNotIn(HOSTS_MARK, self.extract(""))
