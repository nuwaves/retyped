"""
Property-based tests (hypothesis) for the text parsers.

These check invariants over generated input instead of single examples: the
parsers must never crash on odd publisher data, and their output must keep
the shape the rest of the pipeline relies on.
"""

import json
import re

from django.test import SimpleTestCase
from hypothesis import given, settings
from hypothesis import strategies as st

from audio_processing import transcript_manager as tm
from audio_processing.chart_import import feed_key
from audio_processing.speaker_names import (
    MAX_NAME_CHARS,
    apply_names,
    parse_names,
    turns,
)

# Deliberately includes odd whitespace, control characters and non-BMP text.
text = st.text(max_size=200)
label = st.integers(min_value=1, max_value=20).map(lambda n: f"Speaker {n}")


class NormalizeSpeakerProperties(SimpleTestCase):
    @given(st.one_of(st.none(), text), st.booleans())
    def test_result_is_clean_or_none(self, name, zero_based):
        result = tm.normalize_speaker(name, zero_based)
        if result is not None:
            self.assertEqual(result, result.strip())
            self.assertTrue(result)

    @given(st.integers(min_value=0, max_value=999), st.booleans())
    def test_generic_labels_become_speaker_n(self, n, zero_based):
        for raw in (f"SPEAKER_{n:02d}", f"speaker {n}", f"Speaker-{n}"):
            result = tm.normalize_speaker(raw, zero_based)
            self.assertEqual(result, f"Speaker {n + (1 if zero_based else 0)}")

    @given(st.integers(min_value=1, max_value=999))
    def test_normalizing_twice_is_stable(self, n):
        once = tm.normalize_speaker(f"SPEAKER_{n}")
        self.assertEqual(tm.normalize_speaker(once), once)


class ParseTranscriptProperties(SimpleTestCase):
    @given(text)
    def test_plain_text_is_whitespace_normalized(self, content):
        result, has_speakers, end = tm.parse_transcript(content, "html")
        self.assertEqual(result, " ".join(content.split()))
        self.assertFalse(has_speakers)
        self.assertIsNone(end)

    @given(text, st.sampled_from(["vtt", "srt"]))
    def test_cue_parser_never_crashes_on_arbitrary_text(self, content, fmt):
        result, _, end = tm.parse_transcript(content, fmt)
        self.assertIsInstance(result, str)
        self.assertTrue(end is None or end >= 0)

    @given(
        st.lists(
            st.tuples(
                st.integers(0, 3),
                st.integers(0, 59),
                st.integers(0, 59),
                st.text(alphabet="abc xyz", min_size=1, max_size=20),
            ),
            min_size=1,
            max_size=10,
        )
    )
    def test_cue_end_time_is_the_latest_cue_end(self, cues):
        blocks = []
        expected = 0
        for hours, minutes, seconds, body in cues:
            start = f"{hours:02d}:{minutes:02d}:{seconds:02d}.000"
            blocks.append(f"{start} --> {start}\n{body}")
            expected = max(expected, hours * 3600 + minutes * 60 + seconds)
        result, _, end = tm.parse_transcript("WEBVTT\n\n" + "\n\n".join(blocks), "vtt")
        self.assertEqual(end, expected)
        self.assertNotIn("<", result)

    @given(
        st.lists(
            st.fixed_dictionaries(
                {
                    "speaker": st.one_of(st.none(), label, st.just("SPEAKER_00")),
                    "endTime": st.one_of(
                        st.none(), st.floats(0, 10_000), st.just("not a number")
                    ),
                    "body": st.one_of(st.none(), text),
                }
            ),
            max_size=15,
        )
    )
    def test_json_parser_handles_messy_segments(self, segments):
        content = json.dumps({"segments": segments})
        result, has_speakers, end = tm.parse_transcript(content, "json")
        self.assertIsInstance(result, str)
        self.assertTrue(end is None or end >= 0)
        if not has_speakers:
            # Single-speaker output is one run of text, no turn separators.
            self.assertNotIn("\n\n", result)

    @given(st.lists(st.tuples(st.none() | label, text), max_size=15))
    def test_join_turns_has_no_blank_or_repeated_whitespace(self, segments):
        result = tm._join_turns(segments)
        for paragraph in result.split("\n\n"):
            self.assertEqual(paragraph, " ".join(paragraph.split()))


class SpeakerNamesProperties(SimpleTestCase):
    @settings(max_examples=200)
    @given(st.one_of(st.none(), text), st.lists(label, max_size=5, unique=True))
    def test_parse_names_never_crashes_on_arbitrary_model_output(self, content, labels):
        names = parse_names(content, labels)
        if names is not None:
            self.assertLessEqual(set(names), set(labels))

    @given(
        st.lists(label, min_size=1, max_size=5, unique=True),
        st.lists(text, min_size=5, max_size=5),
    )
    def test_parse_names_only_returns_plausible_names(self, labels, candidates):
        content = json.dumps(dict(zip(labels, candidates, strict=False)))
        names = parse_names(content, labels)
        self.assertLessEqual(set(names), set(labels))
        for name in names.values():
            self.assertTrue(name)
            self.assertLessEqual(len(name), MAX_NAME_CHARS)
            self.assertNotIn(":", name)
            self.assertEqual(name, " ".join(name.split()))
            self.assertIsNone(re.match(r"^(Speaker \d+|Unknown)$", name))

    @given(text)
    def test_empty_names_leave_transcript_untouched(self, transcript):
        self.assertEqual(apply_names(transcript, {}), transcript)

    @given(
        st.lists(
            st.tuples(label, st.text(alphabet="abc xyz.", min_size=1, max_size=30)),
            min_size=1,
            max_size=8,
        ),
        st.dictionaries(
            label, st.text(alphabet="ABC xyz", min_size=1, max_size=15), max_size=4
        ),
    )
    def test_apply_names_keeps_turn_count_and_text(self, parsed, names):
        transcript = "\n\n".join(
            f"{who}: {body.strip() or 'x'}" for who, body in parsed
        )
        renamed = apply_names(transcript, names)
        before = turns(transcript)
        # A replacement name may itself fail to re-parse as a label; only the
        # paragraph count and the spoken text are guaranteed.
        self.assertEqual(renamed.count("\n\n"), transcript.count("\n\n"))
        if before is not None:
            for (_, body), paragraph in zip(before, renamed.split("\n\n"), strict=True):
                self.assertTrue(paragraph.endswith(body))


class FeedKeyProperties(SimpleTestCase):
    host = st.from_regex(r"[a-z0-9]{1,10}(\.[a-z0-9]{1,10}){1,2}", fullmatch=True)
    path = st.from_regex(r"(/[a-zA-Z0-9_.-]{1,10}){0,3}", fullmatch=True)

    @given(host, path)
    def test_ignores_scheme_www_case_and_trailing_slash(self, host, path):
        base = feed_key(f"https://{host}{path}")
        self.assertEqual(feed_key(f"http://{host}{path}"), base)
        self.assertEqual(feed_key(f"http://www.{host}{path}/"), base)
        self.assertEqual(feed_key(f"  HTTPS://{host.upper()}{path}  "), base)

    @given(host, path)
    def test_is_idempotent_on_its_own_output_shape(self, host, path):
        key = feed_key(f"https://{host}{path}")
        self.assertEqual(feed_key(f"https://{key}"), key)
