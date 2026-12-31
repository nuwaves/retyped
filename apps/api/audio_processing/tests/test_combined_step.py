"""
Contract for the COMBINED_CALL_ENABLED switch.

Ensures
- Off (the default): the workflow makes the same calls as before.
- On: the summary comes from one call, and tags, entities, quotes and topic from
  a second; a field that fails validation is redone with its single call and the
  others are kept.
Invariants
- A rerun adds no second copy of a tag, entity or quote.
- Failed or unsendable combined calls leave the workflow as with the switch off.
"""

from json import dumps
from unittest.mock import Mock, patch

import requests
from billiard.exceptions import SoftTimeLimitExceeded
from constance import config
from constance.test import override_config
from django.test import TestCase, override_settings

from audio_processing.models import Episode, Podcast
from audio_processing.models.tag import Tag
from audio_processing.models.topic import Topic
from audio_processing.tasks.episode_tasks import process_complete_workflow

TRANSCRIPT = "We talk about warehouses. Warehouses will absorb data lakes soon."
MARKER = "answer with ONE JSON object"
SUMMARY_MARKER = "The transcript of the episode is above."
SUMMARY = "Two people talk about warehouses. " + "They will absorb data lakes. " * 4
SUMMARY = SUMMARY.strip()

# Phrase in each single-call prompt -> (name, reply)
SINGLE = {
    "suggests relevant tags": ("tags", "[TAG]"),
    "podcast transcripts into properly formatted": ("script", "Host: Hi."),
    "Write a summary": ("summary", "single summary"),
    "Extract named entities": (
        "entities",
        '[{"name": "Single Co", "type": "ORGANIZATION"}]',
    ),
    "extract up to 12 of the most": (
        "quotes",
        '{"quotes": [{"text": "single quote text here", "speaker": "A"}]}',
    ),
    "assigns podcast episodes to a topic": ("topic", '{"topic_id": TOPIC}'),
}


@override_settings(LLM_API_KEY="k")
class CombinedStepTest(TestCase):
    def setUp(self):
        for target in (
            "audio_processing.tasks.entity_tasks.index_entity_for_search.delay",
            "audio_processing.utils.llm.time.sleep",
        ):
            patcher = patch(target)
            patcher.start()
            self.addCleanup(patcher.stop)
        podcast = Podcast.objects.create(
            name="Data Show", url="https://example.com/feed.xml"
        )
        self.episode = Episode.objects.create(
            podcast=podcast,
            title="Warehouses",
            raw_audio_url="https://example.com/a.mp3",
            s3_audio_url="s3://bucket/a.mp3",
            transcript=TRANSCRIPT,
        )
        self.tag = Tag.objects.create(name="Data")
        self.topic = Topic.objects.create(topic_id=1, name="Tech", slug="tech")
        self.calls = []
        self.summary = SUMMARY
        self.answer = {
            "tags": [self.tag.id],
            "entities": [{"name": "Acme", "type": "ORGANIZATION"}],
            "quotes": [{"text": "absorb data lakes soon", "speaker": "Unknown"}],
            "topic_id": self.topic.id,
        }
        self.combined_error = None
        self.summary_error = None
        self.bodies = []
        post = patch("audio_processing.utils.llm.requests.post", self.fake_post)
        post.start()
        self.addCleanup(post.stop)

    def fake_post(self, url, headers, json=None, timeout=None):
        prompt = json["messages"][0]["content"]
        self.bodies.append(json)
        if SUMMARY_MARKER in prompt:
            self.calls.append("combined_summary")
            self.summary_body = json
            if self.summary_error:
                raise self.summary_error
            content = self.summary
        elif MARKER in prompt:
            self.calls.append("combined")
            self.combined_body = json
            if self.combined_error:
                raise self.combined_error
            content = self.answer
            content = content if isinstance(content, str) else dumps(self.answer)
        else:
            name, content = next(v for k, v in SINGLE.items() if k in prompt)
            self.calls.append(name)
            content = content.replace("TAG", str(self.tag.id)).replace(
                "TOPIC", str(self.topic.id)
            )
        response = Mock()
        response.json.return_value = {"choices": [{"message": {"content": content}}]}
        return response

    def run_workflow(self):
        self.calls, self.bodies = [], []
        results = self.episode.process_complete_workflow()
        self.episode.refresh_from_db()
        return results

    def state(self):
        e = self.episode
        return (
            sorted(e.tags.values_list("name", flat=True)),
            sorted(e.entities.values_list("name", flat=True)),
            sorted(e.quotes.values_list("text", flat=True)),
            sorted(e.topics.values_list("name", flat=True)),
        )

    def test_off_by_default_makes_the_single_calls(self):
        self.run_workflow()
        self.assertEqual(
            self.calls, ["tags", "script", "summary", "entities", "quotes", "topic"]
        )
        self.assertEqual(self.episode.summary, "single summary")

    @override_config(COMBINED_CALL_ENABLED=True)
    def test_on_two_calls_fill_every_field(self):
        results = self.run_workflow()
        self.assertEqual(self.calls, ["combined_summary", "combined", "script"])
        self.assertEqual(self.episode.summary, SUMMARY)
        self.assertEqual(self.episode.script_transcript, "Host: Hi.")
        self.assertEqual(
            self.state(),
            (["Data"], ["Acme"], ["absorb data lakes soon"], ["Tech"]),
        )
        self.assertEqual(results["errors"], [])
        self.assertEqual(
            (
                results["tags_applied"],
                results["entities_extracted"],
                results["quotes_extracted"],
                results["summary_generated"],
                results["topics_assigned"],
            ),
            (1, 1, 1, True, True),
        )
        self.assertEqual(self.episode.processing_status, "done")

    @override_config(COMBINED_CALL_ENABLED=True, LLM_SERVICE_TIER="flex")
    def test_the_tested_settings_are_the_defaults(self):
        self.run_workflow()
        for body in (self.summary_body, self.combined_body):
            self.assertEqual(body["model"], "deepseek-ai/DeepSeek-V4-Flash-0731")
            self.assertEqual(body["reasoning_effort"], "none")

    def test_the_new_defaults_leave_todays_calls_alone(self):
        self.assertFalse(config.COMBINED_CALL_ENABLED)
        self.run_workflow()
        self.assertEqual(len(self.bodies), 6)
        for body in self.bodies:
            self.assertEqual(body["model"], "deepseek-ai/DeepSeek-V4-Flash")
            self.assertNotIn("reasoning_effort", body)

    @override_config(
        COMBINED_CALL_ENABLED=True,
        COMBINED_CALL_MODEL="vendor/model",
        COMBINED_CALL_REASONING_EFFORT="low",
        LLM_SERVICE_TIER="flex",
    )
    def test_model_and_reasoning_effort_come_from_config(self):
        self.run_workflow()
        for body in (self.summary_body, self.combined_body):
            self.assertEqual(body["model"], "vendor/model")
            self.assertEqual(body["reasoning_effort"], "low")
            self.assertEqual(body["service_tier"], "flex")

    @override_config(COMBINED_CALL_ENABLED=True)
    def test_only_the_failed_field_is_redone(self):
        self.answer["quotes"] = [{"text": "nobody ever said this sentence"}]
        self.run_workflow()
        self.assertEqual(
            self.calls, ["combined_summary", "combined", "script", "quotes"]
        )
        self.assertEqual(self.episode.summary, SUMMARY)
        self.assertEqual(
            self.state(),
            (["Data"], ["Acme"], ["single quote text here"], ["Tech"]),
        )

    @override_config(COMBINED_CALL_ENABLED=True)
    def test_null_topic_is_an_answer(self):
        self.answer["topic_id"] = None
        results = self.run_workflow()
        self.assertEqual(self.calls, ["combined_summary", "combined", "script"])
        self.assertFalse(results["topics_assigned"])
        self.assertEqual(self.state()[3], [])

    @override_config(COMBINED_CALL_ENABLED=True)
    def test_failed_combined_call_falls_back_to_all_single_calls(self):
        response = Mock(status_code=400)
        self.combined_error = requests.exceptions.HTTPError(response=response)
        results = self.run_workflow()
        self.assertEqual(
            self.calls,
            [
                "combined_summary",
                "combined",
                "tags",
                "script",
                "entities",
                "quotes",
                "topic",
            ],
        )
        self.assertEqual(results["errors"], [])
        self.assertEqual(self.episode.summary, SUMMARY)

    @override_config(COMBINED_CALL_ENABLED=True)
    def test_failed_summary_call_redoes_only_the_summary(self):
        self.summary_error = requests.exceptions.HTTPError(
            response=Mock(status_code=400)
        )
        self.run_workflow()
        self.assertEqual(
            self.calls, ["combined_summary", "combined", "script", "summary"]
        )
        self.assertEqual(self.episode.summary, "single summary")

    @override_config(COMBINED_CALL_ENABLED=True)
    def test_thin_summary_is_redone(self):
        self.summary = "Two people talk."
        self.run_workflow()
        self.assertEqual(
            self.calls, ["combined_summary", "combined", "script", "summary"]
        )
        self.assertEqual(self.episode.summary, "single summary")

    @override_config(COMBINED_CALL_ENABLED=True)
    def test_too_long_transcript_uses_the_single_calls(self):
        Episode.objects.filter(pk=self.episode.pk).update(transcript="a " * 80000)
        self.episode.refresh_from_db()
        self.run_workflow()
        self.assertNotIn("combined", self.calls)
        self.assertIn("summary", self.calls)

    @override_config(COMBINED_CALL_ENABLED=True)
    def test_unexpected_error_in_the_step_does_not_fail_the_episode(self):
        with patch(
            "audio_processing.combined_analysis.analyze", side_effect=RuntimeError
        ):
            self.run_workflow()
        self.assertEqual(self.episode.processing_status, "done")
        self.assertEqual(self.episode.summary, "single summary")

    @override_config(COMBINED_CALL_ENABLED=True)
    def test_rerun_duplicates_nothing(self):
        self.run_workflow()
        first = self.state()
        self.answer["quotes"] = [{"text": "We talk about warehouses"}]
        results = self.run_workflow()
        self.assertEqual(self.state(), first)
        self.assertEqual(results["quotes_extracted"], 1)
        self.assertEqual(results["errors"], [])

    @override_config(COMBINED_CALL_ENABLED=True)
    def test_rerun_with_a_failed_quotes_field_adds_no_quotes(self):
        self.run_workflow()
        self.answer["quotes"] = []
        self.run_workflow()
        self.assertNotIn("quotes", self.calls)
        self.assertEqual(self.state()[2], ["absorb data lakes soon"])

    @override_config(COMBINED_CALL_ENABLED=True)
    def test_unstorable_text_only_redoes_that_field(self):
        cases = (
            ("summary", "\x00"),
            ("summary", "\ud800"),
            ("entities", [{"name": "Acme\x00", "type": "PERSON"}]),
            ("quotes", [{"text": "absorb data\x00lakes soon"}]),
        )
        for key, value in cases:
            with self.subTest(value=repr(value)):
                Episode.objects.get(pk=self.episode.pk).quotes.all().delete()
                good = dict(self.answer)
                if key == "summary":
                    self.summary = f"{SUMMARY} {value}"
                else:
                    self.answer[key] = value
                process_complete_workflow(self.episode.pk)
                self.episode.refresh_from_db()
                self.answer, self.summary = good, SUMMARY
                self.assertEqual(self.episode.processing_status, "done")
                self.assertIn(key, self.calls)
                self.calls = []

    @override_config(COMBINED_CALL_ENABLED=True)
    def test_soft_time_limit_in_the_summary_call_is_not_swallowed(self):
        self.summary_error = SoftTimeLimitExceeded()
        with self.assertRaises(SoftTimeLimitExceeded):
            self.run_workflow()
        self.assertEqual(self.calls, ["combined_summary"])

    @override_config(COMBINED_CALL_ENABLED=True)
    def test_soft_time_limit_in_the_second_call_is_not_swallowed(self):
        self.combined_error = SoftTimeLimitExceeded()
        with self.assertRaises(SoftTimeLimitExceeded):
            self.run_workflow()
        self.assertEqual(self.calls, ["combined_summary", "combined"])

    def publish_during(self, call):
        """A publisher transcript is saved while the named request is out."""

        def post(url, headers, json=None, timeout=None):
            response = self.fake_post(url, headers, json=json, timeout=timeout)
            if self.calls[-1] == call:
                Episode.objects.filter(pk=self.episode.pk).update(
                    transcript="Publisher text.", transcript_source="publisher:vtt"
                )
            if self.calls[-1] == "script" and call == "script":
                response.json.return_value = {"choices": [{"message": {"content": ""}}]}
            return response

        with patch("audio_processing.utils.llm.requests.post", post):
            self.run_workflow()
        self.assertEqual(self.episode.transcript, "Publisher text.")
        self.assertEqual(self.episode.transcript_source, "publisher:vtt")

    @override_config(COMBINED_CALL_ENABLED=True)
    def test_transcript_arriving_during_the_combined_call_is_kept(self):
        self.publish_during("combined")
        self.assertEqual(self.episode.summary, SUMMARY)

    @override_config(COMBINED_CALL_ENABLED=True)
    def test_transcript_arriving_during_the_summary_call_is_kept(self):
        self.publish_during("combined_summary")
        self.assertEqual(self.episode.summary, SUMMARY)

    @override_config(COMBINED_CALL_ENABLED=True)
    def test_saving_the_summary_keeps_a_newer_transcript(self):
        self.publish_during("script")
        self.assertEqual(self.episode.summary, SUMMARY)
