"""
Summary, tags, entities, quotes and topic from TWO chat completions:

1. the summary, with today's summary prompt, as markdown;
2. tags, entities, quotes and topic as one JSON object.

(Asked for all five in one JSON object, the model often stopped the summary after
its opening paragraph.) Both prompts start with the transcript.

Pure: no Django settings or database access. The caller passes the transcript,
the allowed tags and topics and a function that sends one request. Every field
of the answers is checked on its own; a field that fails is reported in
Result.errors so the caller can make today's single call for just that field.

    result = analyze(transcript, complete=send, model="...", tags=[...], topics=[...])
    result.values   # {"summary": str, "tags": [id], "entities": [...],
                    #  "quotes": [...], "topic": id or None}, valid fields only
    result.errors   # {field: reason} for requested fields that failed
"""

import hashlib
import json
import re
import unicodedata
from dataclasses import dataclass, field

from audio_processing.prompts import (
    ENTITY_RULES,
    QUOTE_CRITERIA,
    SUMMARY_PURPOSE,
    SUMMARY_RULES,
)

FIELDS = ("summary", "tags", "entities", "quotes", "topic")
ENTITY_TYPES = ("PERSON", "ORGANIZATION", "PRODUCT")

# Same cap as the single summary call. Longer transcripts are not sent here,
# because cutting them would lose entities and tags from the end.
MAX_TRANSCRIPT_CHARS = 156000
# Room for the answers, plus reasoning tokens where the model spends them.
MAX_TOKENS = 16384
SUMMARY_MAX_TOKENS = 8192
MAX_TAGS = 10
MAX_QUOTES = 12
MIN_QUOTE_CHARS = 10
# A summary is thin below these. The prompt asks for 250 to 450 words and 5 to 8
# takeaways; the floors are lower for transcripts too short to support that.
MIN_SUMMARY_WORDS = 180
MIN_TAKEAWAYS = 4
TAKEAWAY_MIN_TRANSCRIPT_WORDS = 600
MAX_NAME_CHARS = 255
MAX_SPEAKER_CHARS = 2000

APOSTROPHES = re.compile("['\u2018\u2019\u02bc\uff07`]")
NOT_WORD = re.compile(r"[\W_]+")
# Postgres refuses NUL and lone surrogates, which JSON escapes can carry.
UNSTORABLE = re.compile("[\x00\ud800-\udfff]")

# Summary markdown, in any language: "## Heading" or a line that is all bold, a
# bulleted or numbered item, and what an opening paragraph must not start with.
HEADING = re.compile(
    r"^[ \t]{0,3}(?:#{1,6}[ \t]+\S.*"
    r"|(\*\*|__)(?!\s)(?:(?!\1).){1,80}\1[ \t]*[:\uff1a]?[ \t]*)$",
    re.M,
)
LIST_ITEM = re.compile(
    r"^[ \t]*(?:(?:[-*+\u2022]|\d{1,3}[.)])[ \t]+|\u30fb[ \t]*)\S", re.M
)
NOT_PROSE = re.compile(r">|([-*_])\1{2,}[ \t]*$", re.M)
# Thai, Lao, Myanmar, Khmer, kana and Chinese characters: written without spaces.
UNSPACED = re.compile(
    "[\u0e00-\u0eff\u1000-\u109f\u1780-\u17ff\u3040-\u30ff"
    "\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uff66-\uff9f]"
)
FENCED = re.compile(r"```(?:markdown|md)?[ \t]*\n(.*?)\n[ \t]*```", re.S | re.I)

# The example values in the second prompt, which a model may send back as its
# answer.
EXAMPLE_NAME = "John Doe"
EXAMPLE_SPEAKER = "Name or Unknown"


@dataclass
class Result:
    values: dict = field(default_factory=dict)
    errors: dict = field(default_factory=dict)


def requested_fields(tags, topics, topic_text=None):
    """
    The fields worth asking for. Tags and topic need a list to choose from, and
    a topic_text of "" means the episode has no title or show notes, which
    today gets no topic.
    """
    skip = set()
    if not tags:
        skip.add("tags")
    if not topics or topic_text == "":
        skip.add("topic")
    return tuple(name for name in FIELDS if name not in skip)


def _context(podcast_name, episode_title, podcast_description, episode_description):
    return f"""Show: {podcast_name}
Episode title: {episode_title}
Show description: {podcast_description}
Episode description: {episode_description}"""


def _field_tasks(wanted, tags, topics, topic_text):
    """Instructions for quotes, entities, tags and topic, in answer order."""
    sections = [
        f"""## Task "quotes"

Extract {MAX_QUOTES} of the most interesting quotes, taken from the whole episode, beginning to end. Give fewer than {MAX_QUOTES} only if the transcript does not hold that many worth keeping.
{QUOTE_CRITERIA}

Copy each quote word for word from the transcript (keep it concise, ideally 1-3 sentences from one speaker). Never tidy, shorten or join what was said. Every quote is a different passage: never repeat one. The speaker is the person's name if identifiable from context, otherwise "Unknown".""",
        f"""## Task "entities"

{ENTITY_RULES}. Each "type" is one of PERSON, ORGANIZATION, PRODUCT.

This list is an index of the episode, not a highlight list: go through the transcript from start to finish and include EVERY person, organization and product that is named, including ones mentioned only once or in passing. An hour of conversation usually names 20 to 60. List each one once.""",
    ]
    if "tags" in wanted:
        sections.append(f"""## Task "tags"

Suggest which of these tags are most relevant, considering the topic, genre, subject matter and themes discussed. Use only the provided tag ids and do not select more than {MAX_TAGS} tags.

Available tags:
{json.dumps(list(tags), indent=2)}""")
    if "topic" in wanted:
        notes = f"\n\nEpisode title and show notes:\n{topic_text}" if topic_text else ""
        sections.append(f"""## Task "topic_id"

Pick the ONE topic from the list that best fits this episode, going by its title and show notes. If none of the topics fit, use null.

Available topics:
{json.dumps(list(topics), indent=2)}{notes}""")
    return sections


FIELD_KEYS = {
    "quotes": '"quotes": [{"text": "exact quote", "speaker": "Name or Unknown"}]',
    "entities": '"entities": [{"name": "John Doe", "type": "PERSON"}]',
    "tags": '"tags": [tag ids]',
    "topic": '"topic_id": topic id or null',
}


def build_summary_prompt(
    transcript,
    *,
    podcast_name="",
    episode_title="",
    podcast_description="",
    episode_description="",
    **_,
):
    """The first call's prompt: today's summary prompt, transcript moved to the front."""
    return "\n\n".join(
        [
            f"## Transcript\n\n{transcript}",
            "The transcript of the episode is above.",
            SUMMARY_PURPOSE,
            _context(
                podcast_name, episode_title, podcast_description, episode_description
            ),
            SUMMARY_RULES,
        ]
    )


def build_prompt(transcript, *, tags=(), topics=(), topic_text=None, **_):
    """The second call's prompt: quotes, entities, tags and topic."""
    wanted = requested_fields(tags, topics, topic_text)
    keys = [FIELD_KEYS[n] for n in FIELD_KEYS if n in wanted]
    return "\n\n".join(
        [
            f"## Transcript\n\n{transcript}",
            "You analyze the podcast episode whose transcript is above. Do every "
            "task below and answer with ONE JSON object and nothing else, with "
            "these keys in this order:\n{" + ", ".join(keys) + "}",
            *_field_tasks(wanted, tags, topics, topic_text),
        ]
    )


def _body(prompt, model, reasoning_effort, max_tokens, temperature, json_mode):
    data = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": temperature,
        "max_tokens": max_tokens,
    }
    if reasoning_effort:
        data["reasoning_effort"] = reasoning_effort
    if json_mode:
        data["response_format"] = {"type": "json_object"}
    return data


def cache_key(transcript):
    return hashlib.sha256(transcript.encode()).hexdigest()[:32]


def build_summary_request(
    transcript,
    *,
    model,
    reasoning_effort=None,
    max_tokens=SUMMARY_MAX_TOKENS,
    temperature=0.3,
    **inputs,
):
    """The summary call's body: plain markdown, no JSON mode."""
    data = _body(
        build_summary_prompt(transcript, **inputs),
        model,
        reasoning_effort,
        max_tokens,
        temperature,
        False,
    )
    data["prompt_cache_key"] = cache_key(transcript)
    return data


def build_request(
    transcript,
    *,
    model,
    reasoning_effort=None,
    max_tokens=MAX_TOKENS,
    temperature=0.3,
    json_mode=True,
    **inputs,
):
    """The second call's body. inputs are build_prompt's keyword arguments."""
    data = _body(
        build_prompt(transcript, **inputs),
        model,
        reasoning_effort,
        max_tokens,
        temperature,
        json_mode,
    )
    data["prompt_cache_key"] = cache_key(transcript)
    return data


def normalize(text):
    """Lower-case words only, so punctuation and spacing don't matter."""
    text = APOSTROPHES.sub("", unicodedata.normalize("NFKC", text).casefold())
    return NOT_WORD.sub(" ", text).strip()


class Invalid(ValueError):
    pass


def _list(value):
    if not isinstance(value, list):
        raise Invalid("not a list")
    return value


def _word_count(text):
    """Words; where there are no spaces, two characters count as one."""
    text, unspaced = UNSPACED.subn(" ", text)
    tokens = text.split()
    if unspaced:
        # Don't count the punctuation left between the removed characters.
        tokens = [t for t in tokens if any(c.isalnum() for c in t)]
    return len(tokens) + unspaced // 2


def summary_problem(markdown, transcript):
    """Why a summary is too thin to publish, or None."""
    size = _word_count(transcript)
    words = _word_count(markdown)
    floor = min(MIN_SUMMARY_WORDS, max(20, size // 10))
    if words < floor:
        return f"summary too short: {words} words, expected at least {floor}"
    start = markdown.lstrip()
    if any(p.match(start) for p in (HEADING, LIST_ITEM, NOT_PROSE)):
        return "summary has no opening paragraph"
    if size < TAKEAWAY_MIN_TRANSCRIPT_WORDS:
        return None
    # Any heading will do: its wording changes with the language and the model.
    heading = HEADING.search(markdown)
    if not heading:
        return "summary has no Key takeaways section"
    bullets = len(LIST_ITEM.findall(markdown, heading.end()))
    need = min(MIN_TAKEAWAYS, max(2, size // 500))
    if bullets < need:
        return f"summary has {bullets} takeaways, expected at least {need}"
    return None


def _summary(value, transcript):
    if not isinstance(value, str) or not value.strip():
        raise Invalid("empty summary")
    value = value.replace("\r\n", "\n")
    value, thoughts = re.subn(r"<think>.*?</think>", "", value, flags=re.DOTALL)
    value = value.strip()
    fenced = FENCED.fullmatch(value)
    if fenced:
        value = fenced.group(1).strip()
    if not value or value.startswith("<think>"):
        raise Invalid("empty summary")
    # A summary may mention <think>, but not beside reasoning we just removed.
    if "</think>" in value or (thoughts and "<think>" in value):
        raise Invalid("unfinished reasoning")
    if UNSTORABLE.search(value):
        raise Invalid("unstorable characters")
    problem = summary_problem(value, transcript)
    if problem:
        raise Invalid(problem)
    return value


def _tags(value, allowed):
    # type() rather than isinstance: True is an int and would pass as tag 1.
    ids = list(
        dict.fromkeys(i for i in _list(value) if type(i) is int and i in allowed)
    )
    if not ids:
        raise Invalid("no tag from the list")
    if len(ids) > MAX_TAGS:
        raise Invalid(f"more than {MAX_TAGS} tags")
    return ids


def _entities(value, transcript):
    haystack = f" {normalize(transcript)} "
    # The prompt's example name, unless somebody really is called that.
    echoed = f" {normalize(EXAMPLE_NAME)} " not in haystack
    found = {}
    for item in _list(value):
        if not isinstance(item, dict):
            continue
        name, kind = item.get("name"), item.get("type")
        if not isinstance(name, str) or kind not in ENTITY_TYPES:
            continue
        name = " ".join(name.split())
        if UNSTORABLE.search(name) or (echoed and name == EXAMPLE_NAME):
            continue
        if name and len(name) <= MAX_NAME_CHARS:
            found[name, kind] = {"name": name, "type": kind}
    if not found:
        raise Invalid("no valid entity")
    return list(found.values())


def _quotes(value, transcript):
    haystack = f" {normalize(transcript)} "
    found = {}
    for item in _list(value):
        if not isinstance(item, dict) or not isinstance(item.get("text"), str):
            continue
        text = item["text"].strip()
        needle = normalize(text)
        if (
            UNSTORABLE.search(text)
            or len(needle) < MIN_QUOTE_CHARS
            or f" {needle} " not in haystack
        ):
            continue
        speaker = item.get("speaker")
        speaker = speaker.strip() if isinstance(speaker, str) else ""
        if speaker == EXAMPLE_SPEAKER or UNSTORABLE.search(speaker):
            speaker = ""
        found.setdefault(
            needle, {"text": text, "speaker": speaker[:MAX_SPEAKER_CHARS] or None}
        )
    if not found:
        raise Invalid("no quote found in the transcript")
    return list(found.values())[:MAX_QUOTES]


def _topic(value, allowed):
    if value is not None and (type(value) is not int or value not in allowed):
        raise Invalid("topic not in the list")
    return value


def _load(content):
    """The first JSON object in the reply, tolerating fences and think blocks."""
    content = re.sub(r"<think>.*?</think>", "", content or "", flags=re.DOTALL)
    start = content.find("{")
    # A block that never closed: what follows is a draft, not the answer.
    if start < 0 or "<think>" in content[:start]:
        return None
    try:
        # strict=False: models put raw newlines inside the markdown summary.
        data, _ = json.JSONDecoder(strict=False).raw_decode(content, start)
    except (ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def parse_summary(content, transcript):
    """The summary call's reply, plain markdown."""
    try:
        return Result(values={"summary": _summary(content or "", transcript)})
    except Invalid as e:
        return Result(errors={"summary": str(e)})


def parse_response(content, transcript, *, tags=(), topics=(), topic_text=None):
    """Validate the second reply field by field. Never raises on a bad reply."""
    wanted = tuple(
        f for f in requested_fields(tags, topics, topic_text) if f != "summary"
    )
    data = _load(content)
    if data is None:
        return _failed(wanted, "no JSON object in the reply")
    checks = {
        "tags": lambda v: _tags(v, {tag["id"] for tag in tags}),
        "entities": lambda v: _entities(v, transcript),
        "quotes": lambda v: _quotes(v, transcript),
        "topic": lambda v: _topic(v, {topic["id"] for topic in topics}),
    }
    result = Result()
    for name in wanted:
        key = "topic_id" if name == "topic" else name
        if key not in data:
            result.errors[name] = "missing"
            continue
        try:
            result.values[name] = checks[name](data[key])
        except Invalid as e:
            result.errors[name] = str(e)
    return result


def _failed(wanted, reason):
    return Result(errors=dict.fromkeys(wanted, reason))


def analyze(
    transcript,
    *,
    complete,
    model,
    reasoning_effort=None,
    max_tokens=MAX_TOKENS,
    temperature=0.3,
    json_mode=True,
    max_chars=MAX_TRANSCRIPT_CHARS,
    reraise=(),
    **inputs,
):
    """
    Make the two calls, summary first, and validate them. complete(request_body)
    returns the reply text; if it raises, that call's fields are reported as
    failed and the other call's are kept, except for the exception types in
    reraise, which are passed on. max_tokens and json_mode apply to the second
    call.
    """
    lists = {
        "tags": inputs.get("tags", ()),
        "topics": inputs.get("topics", ()),
        "topic_text": inputs.get("topic_text"),
    }
    wanted = requested_fields(**lists)
    if not (transcript or "").strip():
        return _failed(wanted, "no transcript")
    if max_chars and len(transcript) > max_chars:
        return _failed(wanted, "transcript too long")
    settings = {
        "model": model,
        "reasoning_effort": reasoning_effort,
        "temperature": temperature,
    }
    try:
        content = complete(build_summary_request(transcript, **settings, **inputs))
    except reraise:
        raise
    except Exception as e:  # the caller falls back to the single call
        result = _failed(("summary",), f"request failed: {e}")
    else:
        result = parse_summary(content, transcript)

    data = build_request(
        transcript,
        max_tokens=max_tokens,
        json_mode=json_mode,
        **settings,
        **inputs,
    )
    try:
        content = complete(data)
    except reraise:
        raise
    except Exception as e:  # the caller falls back to the single calls
        rest = _failed(wanted[1:], f"request failed: {e}")
    else:
        rest = parse_response(content, transcript, **lists)
    result.values.update(rest.values)
    result.errors.update(rest.errors)
    return result
