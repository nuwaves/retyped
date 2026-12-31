"""
A diarized transcript's label gets a name only when the transcript itself
shows that label is that person. All names here are invented.
"""

import json

from django.test import SimpleTestCase

from audio_processing.speaker_evidence import excerpts, judged_names, verified_names


def turns(*pairs):
    return [(f"Speaker {n}", text) for n, text in pairs]


HOST = "Speaker 1"
GUEST = "Speaker 2"
OTHER = "Speaker 3"
FILLER = "Well that is a long and interesting story to tell."


class SelfIntroductionTest(SimpleTestCase):
    def test_introducing_yourself_is_enough(self):
        for line in (
            "Welcome back. I'm Nora Quill.",
            "welcome back i'm nora",
            "My name is Nora Quill and this is the show.",
            "I’M NORA QUILL",
        ):
            with self.subTest(line):
                parsed = turns((1, line), (2, FILLER))
                self.assertEqual(
                    verified_names(parsed, {HOST: "Nora Quill"}),
                    {HOST: "Nora Quill"},
                )

    def test_evidence_moves_a_self_introduced_name_to_its_speaker(self):
        parsed = turns((1, "I'm Nora Quill."), (2, "And I'm Theo Vance."))
        swapped = {HOST: "Theo Vance", GUEST: "Nora Quill"}
        self.assertEqual(
            verified_names(parsed, swapped),
            {HOST: "Nora Quill", GUEST: "Theo Vance"},
        )

    def test_reported_speech_and_possessives_are_not_introductions(self):
        for line in (
            "Then he said, I'm Nora.",
            "She was like I'm Nora and I run this.",
            "I am Nora's biggest fan.",
        ):
            with self.subTest(line):
                parsed = turns((1, line), (2, FILLER))
                self.assertEqual(verified_names(parsed, {HOST: "Nora Quill"}), {})

    def test_a_common_word_first_name_needs_the_surname(self):
        parsed = turns((1, "I am will to believe it."), (2, FILLER))
        self.assertEqual(verified_names(parsed, {HOST: "Will Harker"}), {})


class AddressedTest(SimpleTestCase):
    def assert_guest_is_theo(self, *pairs):
        self.assertEqual(
            verified_names(turns(*pairs), {GUEST: "Theo Vance"}),
            {GUEST: "Theo Vance"},
        )

    def test_asked_by_name_just_before_speaking(self):
        for line in (
            "That is the background. What do you think, Theo?",
            "so that is the background what do you think theo",
            "Theo, how did you get started?",
            "theo can you tell us about that",
            "How about you, Theo?",
            "and theo would you like to go first",
            "theo what's up",
        ):
            with self.subTest(line):
                self.assert_guest_is_theo((1, line), (2, FILLER))

    def test_introduced_just_before_speaking(self):
        for line in (
            "My guest today is Theo Vance.",
            "this week we're joined by theo vance",
            "I'm here with Theo Vance, who studies tides.",
            "and with me today is theo vance",
            "I'm in the studio with my colleague Theo Vance.",
            "Today I'm talking with Theo Vance.",
            "Theo, welcome to the show.",
            "Welcome back, Theo.",
        ):
            with self.subTest(line):
                self.assert_guest_is_theo((1, line), (2, "Thanks for having me."))

    def test_thanked_just_after_speaking(self):
        self.assert_guest_is_theo((2, FILLER), (1, "Thanks, Theo. Let's move on."))

    def test_a_backchannel_does_not_break_the_handover(self):
        self.assert_guest_is_theo(
            (1, "What do you think, Theo?"), (3, "Mhm."), (2, FILLER)
        )


class SpeechToTextSpellingTest(SimpleTestCase):
    def test_a_name_heard_one_letter_off_still_counts(self):
        parsed = turns((1, "hello i'm toben vance"), (2, FILLER))
        self.assertEqual(
            verified_names(parsed, {HOST: "Tobin Vance"}), {HOST: "Tobin Vance"}
        )

    def test_short_names_must_match_exactly(self):
        parsed = turns((1, "i'm joan"), (2, FILLER))
        self.assertEqual(verified_names(parsed, {HOST: "John Vance"}), {})


class NotEvidenceTest(SimpleTestCase):
    def test_a_person_merely_mentioned_stays_unnamed(self):
        for line in (
            "Theo Vance wrote about this last year.",
            "I was talking to my friend about what Theo said.",
            "Have you ever met Theo",
            "It reminds me of Theo's work. What do you think?",
            "Thanks to Theo Vance for the music.",
            "Sometimes I'm talking to Theo and he brings up tides.",
            "The society was later joined by Theo Vance.",
            "I met Theo. Then we walked. When I saw Theo did you hear",
            "My guest today is Theo Vance and Mira Sole.",
        ):
            with self.subTest(line):
                parsed = turns((1, line), (2, FILLER))
                self.assertEqual(verified_names(parsed, {GUEST: "Theo Vance"}), {})

    def test_a_speaker_who_says_the_name_is_not_that_person(self):
        parsed = turns(
            (1, "What do you think, Theo?"),
            (2, "Theo has a point about the tides, I would say."),
        )
        self.assertEqual(verified_names(parsed, {GUEST: "Theo Vance"}), {})

    def test_the_show_name_is_not_a_mention(self):
        parsed = turns(
            (1, "What do you think, Theo?"),
            (2, "This is the Theo Vance Show and I think so."),
        )
        self.assertEqual(
            verified_names(parsed, {GUEST: "Theo Vance"}, "The Theo Vance Show"),
            {GUEST: "Theo Vance"},
        )

    def test_address_evidence_must_agree_with_the_model(self):
        parsed = turns((1, "What do you think, Theo?"), (2, FILLER), (3, FILLER))
        self.assertEqual(verified_names(parsed, {OTHER: "Theo Vance"}), {})

    def test_evidence_pointing_at_two_labels_equally_names_neither(self):
        parsed = turns(
            (1, "What do you think, Theo?"),
            (2, FILLER),
            (1, "How about you, Theo?"),
            (3, FILLER),
        )
        proposed = {GUEST: "Theo Vance", OTHER: "Theo Vance"}
        self.assertEqual(verified_names(parsed, proposed), {})


class OneNameOneLabelTest(SimpleTestCase):
    def test_one_name_never_lands_on_two_labels(self):
        parsed = turns((1, "I'm Nora Quill."), (2, "I'm Nora Quill."))
        proposed = {HOST: "Nora Quill", GUEST: "Nora"}
        self.assertEqual(verified_names(parsed, proposed), {})

    def test_one_label_never_gets_two_names(self):
        parsed = turns((1, "I'm Nora Quill. I'm Theo Vance."), (2, FILLER))
        proposed = {HOST: "Nora Quill", GUEST: "Theo Vance"}
        self.assertEqual(verified_names(parsed, proposed), {})

    def test_nothing_proposed_names_nothing(self):
        self.assertEqual(verified_names(turns((1, "I'm Nora."), (2, FILLER)), {}), {})


class ExcerptTest(SimpleTestCase):
    """What the second model call is shown, and what its answer may claim."""

    PARSED = turns(
        (1, "Our next voice needs little introduction, Theo Vance everyone."),
        (2, FILLER),
        (1, "one two " * 20 + "and Theo Vance wrote that " + "three four " * 40),
        (3, FILLER),
    )

    def found(self, parsed=None):
        return excerpts(parsed or self.PARSED, ["Theo Vance"])

    def test_only_names_at_the_edge_of_a_turn_are_offered(self):
        (only,) = self.found()
        self.assertEqual(only["name"], "Theo Vance")
        self.assertEqual(only["labels"], {GUEST})
        self.assertIn("introduction, theo vance everyone", only["text"])

    def test_an_answer_must_cite_an_excerpt_that_allows_the_label(self):
        found = self.found()

        def judge(label, number, name="Theo Vance"):
            reply = json.dumps({name: {"label": label, "excerpt": number}})
            return judged_names(reply, self.PARSED, found)

        self.assertEqual(judge(GUEST, 1), {GUEST: "Theo Vance"})
        self.assertEqual(judge(OTHER, 1), {})
        self.assertEqual(judge(HOST, 1), {})
        self.assertEqual(judge(GUEST, 2), {})
        self.assertEqual(judge(GUEST, 1, "Mira Sole"), {})

    def test_bad_replies_name_nothing(self):
        for reply in (
            None,
            "",
            "no",
            "[1]",
            '{"Theo Vance": null}',
            '{"Theo Vance": "Speaker 2"}',
            '{"Theo Vance": {"label": ["x"], "excerpt": 1}}',
        ):
            with self.subTest(reply):
                self.assertEqual(judged_names(reply, self.PARSED, self.found()), {})

    def test_a_speaker_who_says_the_name_is_still_refused(self):
        parsed = turns(
            (1, "Over now to Theo Vance."),
            (2, "Theo is someone I have read a lot."),
        )
        reply = json.dumps({"Theo Vance": {"label": GUEST, "excerpt": 1}})
        self.assertEqual(judged_names(reply, parsed, self.found(parsed)), {})

    def test_two_names_for_one_label_name_neither(self):
        parsed = turns((1, "Please meet Theo Vance and Mira Sole."), (2, FILLER))
        found = excerpts(parsed, ["Theo Vance", "Mira Sole"])
        reply = json.dumps(
            {e["name"]: {"label": GUEST, "excerpt": n} for n, e in enumerate(found, 1)}
        )
        self.assertEqual(judged_names(reply, parsed, found), {})
