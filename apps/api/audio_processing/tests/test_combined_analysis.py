"""The one-call analysis: what it asks for and what it accepts back."""

import json

from django.test import SimpleTestCase

from audio_processing import combined_analysis as ca

TRANSCRIPT = (
    "Welcome to the show. Today we talk about warehouses.\n\n"
    "I think warehouses won't disappear; they’ll absorb data lakes, "
    "within five years!"
)
TAGS = [{"id": i, "name": f"tag{i}", "description": f"d{i}"} for i in range(1, 15)]
TOPICS = [{"id": 3, "name": "Technology", "description": "tech"}]
INPUTS = {
    "tags": TAGS,
    "topics": TOPICS,
    "topic_text": "Warehouses\n\nShow notes",
    "podcast_name": "Data Show",
    "episode_title": "Warehouses",
    "podcast_description": "About data",
    "episode_description": "With Fraser",
}


def answer(**changes):
    data = {
        "summary": "Two people talk.\n\n## Key takeaways\n\n- A point",
        "tags": [1, 2],
        "entities": [{"name": "Bill Gates", "type": "PERSON"}],
        "quotes": [{"text": "they'll absorb data lakes", "speaker": "Fraser"}],
        "topic_id": 3,
    }
    data.update(changes)
    return json.dumps(data)


def parse(content, transcript=TRANSCRIPT, tags=TAGS, topics=TOPICS):
    return ca.parse_response(content, transcript, tags=tags, topics=topics)


class BuildRequestTest(SimpleTestCase):
    def test_transcript_and_lists_are_in_one_message(self):
        data = ca.build_request(TRANSCRIPT, model="m", **INPUTS)
        self.assertEqual(data["model"], "m")
        self.assertEqual(len(data["messages"]), 1)
        prompt = data["messages"][0]["content"]
        self.assertEqual(prompt.count(TRANSCRIPT), 1)
        for text in ('"tag14"', '"Technology"', "Data Show", "With Fraser"):
            self.assertIn(text, prompt)
        self.assertNotIn("reasoning_effort", data)
        self.assertEqual(data["response_format"], {"type": "json_object"})

    def test_keeps_the_rules_of_the_separate_prompts(self):
        prompt = ca.build_request(TRANSCRIPT, model="m", **INPUTS)["messages"][0][
            "content"
        ]
        for rule in (
            "250 to 450 words",
            "Leave out sponsor reads",
            "'Bill Gates' and not 'William Gates'",
            "up to 12",
            "Controversial or thought-provoking",
            "not select more than 10 tags",
        ):
            self.assertIn(rule, prompt)

    def test_reasoning_effort_and_json_mode_are_configurable(self):
        data = ca.build_request(
            TRANSCRIPT, model="m", reasoning_effort="low", json_mode=False, **INPUTS
        )
        self.assertEqual(data["reasoning_effort"], "low")
        self.assertNotIn("response_format", data)

    def test_fields_without_a_list_are_not_asked_for(self):
        data = ca.build_request(TRANSCRIPT, model="m", tags=[], topics=[])
        prompt = data["messages"][0]["content"]
        self.assertNotIn('"topic_id"', prompt)
        self.assertNotIn('"tags"', prompt)


class ParseResponseTest(SimpleTestCase):
    def test_good_answer(self):
        result = parse(answer())
        self.assertEqual(result.errors, {})
        self.assertEqual(set(result.values), set(ca.FIELDS))
        self.assertEqual(result.values["tags"], [1, 2])
        self.assertEqual(result.values["topic"], 3)

    def test_code_fence_think_block_and_raw_newlines(self):
        raw = answer().replace("\\n", "\n")
        result = parse(f"<think>{{}}</think>```json\n{raw}\n```")
        self.assertEqual(result.errors, {})

    def test_unreadable_answers_fail_every_field(self):
        for content in (None, "", "no json", "[1]", '{"summary": "cut'):
            with self.subTest(content=content):
                result = parse(content)
                self.assertEqual(result.values, {})
                self.assertEqual(set(result.errors), set(ca.FIELDS))

    def assert_only_failed(self, result, field):
        self.assertEqual(set(result.errors), {field})
        self.assertEqual(set(result.values), set(ca.FIELDS) - {field})

    def test_each_field_fails_alone(self):
        cases = {
            "summary": ["", "  ", None, 5, "<think>x</think>"],
            "tags": [list(range(1, 12)), [99], [], "1,2", [True], ["1"]],
            "entities": [[], "x", [{"name": "X", "type": "PLACE"}], [{"name": " "}]],
            "quotes": [
                [],
                "x",
                [{"text": "this was never said at all"}],
                [{"text": "arehouses won't disapp"}],
                [{"text": "warehouse"}],
                [{"speaker": "A"}],
            ],
            "topic": [99, "3", True, [3]],
        }
        for field, values in cases.items():
            key = "topic_id" if field == "topic" else field
            for value in values:
                with self.subTest(field=field, value=value):
                    self.assert_only_failed(parse(answer(**{key: value})), field)

    def test_missing_key_fails_that_field(self):
        data = json.loads(answer())
        del data["topic_id"]
        self.assert_only_failed(parse(json.dumps(data)), "topic")

    def test_null_topic_means_no_topic_fits(self):
        result = parse(answer(topic_id=None))
        self.assertEqual(result.errors, {})
        self.assertIsNone(result.values["topic"])

    def test_bad_items_are_dropped_and_good_ones_kept(self):
        result = parse(
            answer(
                tags=[2, 2, 99, 1],
                entities=[
                    {"name": "Acme", "type": "ORGANIZATION"},
                    {"name": "Acme", "type": "ORGANIZATION"},
                    {"name": "Paris", "type": "PLACE"},
                    {"name": "x" * 256, "type": "PERSON"},
                    "junk",
                    {"name": "Y", "type": ["PERSON"]},
                ],
                quotes=[
                    {"text": "I think warehouses wont disappear, they'll absorb"},
                    {"text": "Invented words nobody spoke", "speaker": "A"},
                    {"text": "DATA LAKES   within five years.", "speaker": " "},
                ],
            )
        )
        self.assertEqual(result.errors, {})
        self.assertEqual(result.values["tags"], [2, 1])
        self.assertEqual(
            result.values["entities"], [{"name": "Acme", "type": "ORGANIZATION"}]
        )
        self.assertEqual(
            [q["text"][:10] for q in result.values["quotes"]],
            ["I think wa", "DATA LAKES"],
        )
        self.assertIsNone(result.values["quotes"][1]["speaker"])

    def test_at_most_twelve_quotes(self):
        words = [f"word{i:02d} again" for i in range(20)]
        result = parse(
            answer(quotes=[{"text": w} for w in words]), transcript=" ".join(words)
        )
        self.assertEqual(len(result.values["quotes"]), 12)

    def test_unrequested_fields_are_ignored(self):
        result = parse(answer(), tags=[], topics=[])
        self.assertEqual(set(result.values), {"summary", "entities", "quotes"})
        self.assertEqual(result.errors, {})


class AnalyzeTest(SimpleTestCase):
    def test_calls_once(self):
        calls = []

        def complete(data):
            calls.append(data)
            return answer()

        result = ca.analyze(TRANSCRIPT, complete=complete, model="m", **INPUTS)
        self.assertEqual(len(calls), 1)
        self.assertEqual(result.errors, {})

    def test_failed_call_fails_every_field(self):
        def complete(data):
            raise RuntimeError("boom")

        result = ca.analyze(TRANSCRIPT, complete=complete, model="m", **INPUTS)
        self.assertEqual(result.values, {})
        self.assertEqual(set(result.errors), set(ca.FIELDS))

    def test_too_long_or_empty_transcript_is_not_sent(self):
        def complete(data):
            self.fail("called")

        for transcript in ("", "  ", "a" * (ca.MAX_TRANSCRIPT_CHARS + 1)):
            result = ca.analyze(transcript, complete=complete, model="m", **INPUTS)
            self.assertEqual(result.values, {})


class UnstorableTextTest(SimpleTestCase):
    """Postgres refuses NUL and lone surrogates, so no field may carry them."""

    BAD = ("\x00", "\ud800", "\udc00")

    def test_summary_fails_alone(self):
        for bad in self.BAD:
            result = parse(answer(summary=f"good{bad}summary"))
            self.assertEqual(set(result.errors), {"summary"}, repr(bad))

    def test_entity_is_dropped(self):
        for bad in self.BAD:
            acme = {"name": f"Acme{bad}", "type": "ORGANIZATION"}
            good = {"name": "Bill Gates", "type": "PERSON"}
            result = parse(answer(entities=[acme, good]))
            self.assertEqual(result.values["entities"], [good], repr(bad))
            self.assertEqual(set(parse(answer(entities=[acme])).errors), {"entities"})

    def test_quote_is_dropped_and_speaker_cleared(self):
        for bad in self.BAD:
            text = "they'll absorb data lakes"
            result = parse(answer(quotes=[{"text": f"they'll absorb data{bad}lakes"}]))
            self.assertEqual(set(result.errors), {"quotes"}, repr(bad))
            result = parse(answer(quotes=[{"text": text, "speaker": f"F{bad}"}]))
            self.assertEqual(
                result.values["quotes"], [{"text": text, "speaker": None}], repr(bad)
            )


class UnclosedThinkTest(SimpleTestCase):
    def test_a_draft_inside_unfinished_reasoning_is_not_the_answer(self):
        for content in (
            "<think>Maybe " + answer(),
            "<think>done</think><think>again " + answer(),
        ):
            result = parse(content)
            self.assertEqual(result.values, {})
            self.assertEqual(set(result.errors), set(ca.FIELDS))
        result = parse("<think>unfinished " + answer(), tags=[], topics=[])
        self.assertEqual(result.values, {})

    def test_summary_that_is_only_unfinished_reasoning(self):
        result = parse(answer(summary="<think>Let me summarise"))
        self.assertEqual(set(result.errors), {"summary"})

    def test_a_summary_that_mentions_the_tag_is_kept(self):
        text = "Models print a <think> tag."
        self.assertEqual(parse(answer(summary=text)).values["summary"], text)


class EchoedTemplateTest(SimpleTestCase):
    def test_the_template_is_not_data(self):
        result = parse(
            answer(
                summary="the summary, as markdown",
                entities=[{"name": "John Doe", "type": "PERSON"}],
                quotes=[{"text": "exact quote", "speaker": "Name or Unknown"}],
            )
        )
        self.assertEqual(set(result.errors), {"summary", "entities", "quotes"})

    def test_the_placeholder_speaker_is_no_speaker(self):
        quote = {"text": "they'll absorb data lakes", "speaker": "Name or Unknown"}
        result = parse(answer(quotes=[quote]))
        self.assertIsNone(result.values["quotes"][0]["speaker"])

    def test_a_john_doe_who_is_in_the_transcript_is_kept(self):
        john = {"name": "John Doe", "type": "PERSON"}
        result = parse(
            answer(entities=[john]), transcript=TRANSCRIPT + " I'm John Doe."
        )
        self.assertEqual(result.values["entities"], [john])


class ReraiseTest(SimpleTestCase):
    def test_named_errors_are_not_swallowed(self):
        class Stop(Exception):
            pass

        def complete(data):
            raise Stop

        with self.assertRaises(Stop):
            ca.analyze(
                TRANSCRIPT, complete=complete, model="m", reraise=(Stop,), **INPUTS
            )
