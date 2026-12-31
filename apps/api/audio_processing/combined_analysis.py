"""
Summary, tags, entities, quotes and topic from ONE chat completion, so the
transcript is paid for once.

Pure: no Django settings or database access. The caller passes the transcript,
the allowed tags and topics and a function that sends the request. Every field
of the answer is checked on its own; a field that fails is reported in
Result.errors so the caller can make today's single call for just that field.

    result = analyze(transcript, complete=send, model="...", tags=[...], topics=[...])
    result.values   # {"summary": str, "tags": [id], "entities": [...],
                    #  "quotes": [...], "topic": id or None}, valid fields only
    result.errors   # {field: reason} for requested fields that failed
"""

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

# Same cap as the summary call. Longer transcripts are not combined, because
# cutting them would lose entities and tags from the end.
MAX_TRANSCRIPT_CHARS = 156000
# Room for all five answers, plus reasoning tokens where the model spends them.
MAX_TOKENS = 16384
MAX_TAGS = 10
MAX_QUOTES = 12
MIN_QUOTE_CHARS = 10
MAX_NAME_CHARS = 255
MAX_SPEAKER_CHARS = 2000

APOSTROPHES = re.compile("['\u2018\u2019\u02bc\uff07`]")
NOT_WORD = re.compile(r"[\W_]+")
# Postgres refuses NUL and lone surrogates, which JSON escapes can carry.
UNSTORABLE = re.compile("[\x00\ud800-\udfff]")

# The example values in the prompt, which a model may send back as its answer.
EXAMPLE_SUMMARY = "the summary, as markdown"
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


def build_prompt(
    transcript,
    *,
    tags=(),
    topics=(),
    topic_text=None,
    podcast_name="",
    episode_title="",
    podcast_description="",
    episode_description="",
):
    wanted = requested_fields(tags, topics, topic_text)
    keys = {
        "summary": f'"summary": "{EXAMPLE_SUMMARY}"',
        "tags": '"tags": [tag ids]',
        "entities": f'"entities": [{{"name": "{EXAMPLE_NAME}", "type": "PERSON"}}]',
        "quotes": f'"quotes": [{{"text": "exact quote", "speaker": "{EXAMPLE_SPEAKER}"}}]',
        "topic": '"topic_id": topic id or null',
    }
    sections = [
        "You analyze one podcast episode. The transcript is at the end. Do every "
        "task below and answer with ONE JSON object and nothing else, shaped "
        "like this:\n{" + ", ".join(keys[name] for name in wanted) + "}",
        f"""Show: {podcast_name}
Episode title: {episode_title}
Show description: {podcast_description}
Episode description: {episode_description}""",
        f"""## Task "summary"

{SUMMARY_PURPOSE}

The structure and rules below apply to the text of the "summary" string only.

{SUMMARY_RULES}""",
    ]
    if "tags" in wanted:
        sections.append(f"""## Task "tags"

Suggest which of these tags are most relevant, considering the topic, genre, subject matter and themes discussed. Use only the provided tag ids and do not select more than {MAX_TAGS} tags.

Available tags:
{json.dumps(list(tags), indent=2)}""")
    sections.append(f"""## Task "entities"

{ENTITY_RULES}. Each "type" is one of PERSON, ORGANIZATION, PRODUCT.""")
    sections.append(f"""## Task "quotes"

Extract up to {MAX_QUOTES} of the most interesting quotes.
{QUOTE_CRITERIA}

Copy each quote word for word from the transcript (keep it concise, ideally 1-3 sentences from one speaker). The speaker is the person's name if identifiable from context, otherwise "Unknown".""")
    if "topic" in wanted:
        notes = f"\n\nEpisode title and show notes:\n{topic_text}" if topic_text else ""
        sections.append(f"""## Task "topic_id"

Pick the ONE topic from the list that best fits this episode, going by its title and show notes. If none of the topics fit, use null.

Available topics:
{json.dumps(list(topics), indent=2)}{notes}""")
    sections.append(f"## Transcript\n\n{transcript}")
    return "\n\n".join(sections)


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
    """The chat completion body. inputs are build_prompt's keyword arguments."""
    data = {
        "model": model,
        "messages": [{"role": "user", "content": build_prompt(transcript, **inputs)}],
        "temperature": temperature,
        "max_tokens": max_tokens,
    }
    if reasoning_effort:
        data["reasoning_effort"] = reasoning_effort
    if json_mode:
        data["response_format"] = {"type": "json_object"}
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


def _summary(value):
    if not isinstance(value, str) or not value.strip():
        raise Invalid("empty summary")
    value = re.sub(r"<think>.*?</think>", "", value, flags=re.DOTALL).strip()
    if not value or value.startswith("<think>"):
        raise Invalid("empty summary")
    if UNSTORABLE.search(value):
        raise Invalid("unstorable characters")
    if normalize(value) == normalize(EXAMPLE_SUMMARY):
        raise Invalid("the prompt's example")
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


def parse_response(content, transcript, *, tags=(), topics=(), topic_text=None):
    """Validate the reply field by field. Never raises on a bad reply."""
    wanted = requested_fields(tags, topics, topic_text)
    data = _load(content)
    if data is None:
        return _failed(wanted, "no JSON object in the reply")
    checks = {
        "summary": _summary,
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
    Make the one call and validate it. complete(request_body) returns the reply
    text; if it raises, every requested field is reported as failed, except
    for the exception types in reraise, which are passed on.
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
        return _failed(wanted, "transcript too long for one call")
    data = build_request(
        transcript,
        model=model,
        reasoning_effort=reasoning_effort,
        max_tokens=max_tokens,
        temperature=temperature,
        json_mode=json_mode,
        **inputs,
    )
    try:
        content = complete(data)
    except reraise:
        raise
    except Exception as e:  # the caller falls back to the single calls
        return _failed(wanted, f"request failed: {e}")
    return parse_response(content, transcript, **lists)
