"""The two-call analysis: what it asks for and what it accepts back."""

import json

from django.test import SimpleTestCase

from audio_processing import combined_analysis as ca

REST = ca.FIELDS[1:]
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


SUMMARY = "Two people talk about warehouses. " + "They will absorb data lakes. " * 4
SUMMARY = SUMMARY.strip()
# Long enough that a summary needs its takeaways and length.
LONG = "word " * 3000


def markdown(words=250, bullets=6, heading="## Key takeaways"):
    points = "\n".join(
        "- " + "point " * (words // max(bullets, 1)) for _ in range(bullets)
    )
    return f"Two people talk about warehouses.\n\n{heading}\n\n{points}"


def answer(**changes):
    data = {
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
    def requests(self, **kwargs):
        return (
            ca.build_summary_request(TRANSCRIPT, model="m", **INPUTS, **kwargs),
            ca.build_request(TRANSCRIPT, model="m", **INPUTS, **kwargs),
        )

    def test_both_prompts_start_with_the_same_transcript(self):
        summary, rest = self.requests()
        for data in (summary, rest):
            self.assertEqual(data["model"], "m")
            prompt = data["messages"][0]["content"]
            self.assertTrue(prompt.startswith(f"## Transcript\n\n{TRANSCRIPT}"))
            self.assertEqual(prompt.count(TRANSCRIPT), 1)
        self.assertEqual(summary["prompt_cache_key"], rest["prompt_cache_key"])
        self.assertNotIn("response_format", summary)
        self.assertEqual(rest["response_format"], {"type": "json_object"})

    def test_keeps_the_rules_of_the_separate_prompts(self):
        summary, rest = (d["messages"][0]["content"] for d in self.requests())
        for rule in ("250 to 450 words", "Leave out sponsor reads", "With Fraser"):
            self.assertIn(rule, summary)
        for rule in (
            "'Bill Gates' and not 'William Gates'",
            "Extract 12 of the most interesting quotes",
            "include EVERY person",
            "Controversial or thought-provoking",
            "not select more than 10 tags",
            '"tag14"',
            '"Technology"',
        ):
            self.assertIn(rule, rest)

    def test_reasoning_effort_and_json_mode_are_configurable(self):
        summary, rest = self.requests(reasoning_effort="none")
        self.assertEqual(summary["reasoning_effort"], "none")
        self.assertEqual(rest["reasoning_effort"], "none")
        data = ca.build_request(TRANSCRIPT, model="m", json_mode=False, **INPUTS)
        self.assertNotIn("reasoning_effort", data)
        self.assertNotIn("response_format", data)

    def test_fields_without_a_list_are_not_asked_for(self):
        data = ca.build_request(TRANSCRIPT, model="m", tags=[], topics=[])
        prompt = data["messages"][0]["content"]
        self.assertNotIn('"topic_id"', prompt)
        self.assertNotIn('"tags"', prompt)


class SummaryTest(SimpleTestCase):
    def assert_thin(self, text, transcript=LONG):
        result = ca.parse_summary(text, transcript)
        self.assertEqual(set(result.errors), {"summary"}, str(text)[:80])

    def assert_ok(self, text, transcript=LONG):
        self.assertEqual(ca.parse_summary(text, transcript).errors, {})

    def test_full_summary_passes(self):
        self.assert_ok(markdown())

    def test_empty_or_thin_summaries_fail(self):
        for text in (
            None,
            "",
            "<think>x</think>",
            "A single opening paragraph. " * 30,
            markdown(words=100),
            markdown(bullets=3),
            markdown().split("\n\n", 1)[1],
        ):
            self.assert_thin(text)

    def test_formatting_does_not_matter(self):
        for heading in (
            "## KEY TAKEAWAYS",
            "## Key Takeaways:",
            "### Key takeaways",
            "**Key takeaways**",
            "**Key takeaways:**",
            "**Key takeaways**:",
            "## Points clés",
            "## Highlights",
        ):
            self.assert_ok(markdown(heading=heading))
        numbered = markdown().replace("\n- ", "\n1. ")
        self.assert_ok(numbered)
        self.assert_ok(numbered.replace("1. ", "1) "))
        self.assert_ok(markdown().replace("\n", "\r\n"))
        self.assert_ok(markdown().replace("\n- ", "\n### Theme\n- "))
        for opening in ("**Two people** talk.", "*Two people* talk.", "_Two_ talk."):
            self.assert_ok(f"{opening}\n\n{markdown()}")

    def test_languages_without_spaces(self):
        point = "- " + "倉庫はデータレイクを吸収すると述べた。" * 4
        text = "二人が倉庫について話す。\n\n## 重要なポイント\n\n" + "\n".join(
            [point] * 6
        )
        self.assert_ok(text, "倉庫の話をします。" * 1000)
        self.assert_thin("二人が倉庫について話す。" * 3, "倉庫の話をします。" * 1000)

    def test_a_list_or_heading_is_not_an_opening_paragraph(self):
        body = markdown()
        for start in ("**Overview**", "# Title", "1. First", "- First", "> Quote"):
            self.assert_thin(f"{start}\n\n{body}")

    def test_markdown_fence_is_removed(self):
        for fence in ("```markdown", "```md", "```"):
            text = f"{fence}\n{markdown()}\n```"
            result = ca.parse_summary(text, LONG)
            self.assertEqual(result.values, {"summary": markdown().strip()})

    def test_leftover_reasoning_is_rejected(self):
        for text in (
            f"Let me draft this.\n</think>\n\n{markdown()}",
            f"<think>a</think>\n\n{markdown()}\n<think>Now check",
            f"<think>a</think>Draft: <think>b\n\n{markdown()}",
        ):
            self.assert_thin(text)

    def test_short_episodes_need_less(self):
        self.assert_ok(SUMMARY, TRANSCRIPT)
        self.assert_ok(markdown(words=90, bullets=2), "word " * 900)
        self.assert_thin("Too short.", TRANSCRIPT)


class ParseResponseTest(SimpleTestCase):
    def test_good_answer(self):
        result = parse(answer())
        self.assertEqual(result.errors, {})
        self.assertEqual(set(result.values), set(REST))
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
                self.assertEqual(set(result.errors), set(REST))

    def assert_only_failed(self, result, field):
        self.assertEqual(set(result.errors), {field})
        self.assertEqual(set(result.values), set(REST) - {field})

    def test_each_field_fails_alone(self):
        cases = {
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

    def test_a_repeated_quote_is_kept_once(self):
        first = {"text": "they'll absorb data lakes", "speaker": "Fraser"}
        repeats = [
            first,
            dict(first),
            {"text": "They\u2019ll absorb  data lakes!", "speaker": "Someone else"},
            {"text": "within five years", "speaker": "Fraser"},
            dict(first),
        ]
        result = parse(answer(quotes=repeats))
        self.assertEqual(
            result.values["quotes"],
            [first, {"text": "within five years", "speaker": "Fraser"}],
        )

    def test_at_most_twelve_quotes(self):
        words = [f"word{i:02d} again" for i in range(20)]
        result = parse(
            answer(quotes=[{"text": w} for w in words]), transcript=" ".join(words)
        )
        self.assertEqual(len(result.values["quotes"]), 12)

    def test_unrequested_fields_are_ignored(self):
        result = parse(answer(), tags=[], topics=[])
        self.assertEqual(set(result.values), {"entities", "quotes"})
        self.assertEqual(result.errors, {})


class AnalyzeTest(SimpleTestCase):
    def run_analyze(self, *replies):
        calls, queue = [], list(replies)

        def complete(data):
            calls.append(data)
            reply = queue.pop(0)
            if isinstance(reply, Exception):
                raise reply
            return reply

        result = ca.analyze(TRANSCRIPT, complete=complete, model="m", **INPUTS)
        return result, calls

    def test_two_calls_summary_first(self):
        result, calls = self.run_analyze(SUMMARY, answer())
        self.assertEqual(len(calls), 2)
        self.assertNotIn("response_format", calls[0])
        self.assertEqual(result.errors, {})
        self.assertEqual(set(result.values), set(ca.FIELDS))
        self.assertEqual(result.values["summary"], SUMMARY)

    def test_one_failed_call_keeps_the_other(self):
        result, _ = self.run_analyze(RuntimeError("boom"), answer())
        self.assertEqual(set(result.errors), {"summary"})
        self.assertEqual(set(result.values), set(REST))
        result, _ = self.run_analyze(SUMMARY, RuntimeError("boom"))
        self.assertEqual(set(result.errors), set(REST))
        self.assertEqual(set(result.values), {"summary"})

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
            result = ca.parse_summary(f"{SUMMARY} good{bad}summary", TRANSCRIPT)
            self.assertEqual(
                result.errors, {"summary": "unstorable characters"}, repr(bad)
            )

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
            self.assertEqual(set(result.errors), set(REST))
        result = parse("<think>unfinished " + answer(), tags=[], topics=[])
        self.assertEqual(result.values, {})

    def test_summary_that_is_only_unfinished_reasoning(self):
        result = ca.parse_summary(f"<think>Let me summarise. {SUMMARY}", TRANSCRIPT)
        self.assertEqual(result.errors, {"summary": "empty summary"})

    def test_a_summary_that_mentions_the_tag_is_kept(self):
        text = f"{SUMMARY} Models print a <think> tag."
        result = ca.parse_summary(text, TRANSCRIPT)
        self.assertEqual(result.values["summary"], text)


class EchoedTemplateTest(SimpleTestCase):
    def test_the_template_is_not_data(self):
        result = parse(
            answer(
                entities=[{"name": "John Doe", "type": "PERSON"}],
                quotes=[{"text": "exact quote", "speaker": "Name or Unknown"}],
            )
        )
        self.assertEqual(set(result.errors), {"entities", "quotes"})
        result = ca.parse_summary("the summary, as markdown", TRANSCRIPT)
        self.assertEqual(set(result.errors), {"summary"})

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
    class Stop(Exception):
        pass

    def run_failing(self, failing, **kwargs):
        """analyze() with the given call (1 or 2) raising Stop."""
        sent = []

        def complete(data):
            sent.append(data)
            if len(sent) == failing:
                raise self.Stop
            return SUMMARY if len(sent) == 1 else answer()

        try:
            return ca.analyze(
                TRANSCRIPT, complete=complete, model="m", **INPUTS, **kwargs
            )
        finally:
            self.sent = len(sent)

    def test_named_errors_are_not_swallowed_in_either_call(self):
        for failing in (1, 2):
            with self.subTest(call=failing), self.assertRaises(self.Stop):
                self.run_failing(failing, reraise=(self.Stop,))
            self.assertEqual(self.sent, failing)

    def test_other_errors_fail_only_that_call(self):
        first = self.run_failing(1)
        self.assertEqual(set(first.errors), {"summary"})
        self.assertEqual(set(first.values), set(REST))
        second = self.run_failing(2)
        self.assertEqual(set(second.errors), set(REST))
        self.assertEqual(second.values, {"summary": SUMMARY})
