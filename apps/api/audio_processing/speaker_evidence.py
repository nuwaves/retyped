"""
Decide which proposed speaker names a diarized transcript actually supports.

The model is good at listing who an episode involves and poor at telling a
speaker from a person being talked about. So its names are only proposals:
a label gets one when its own turns introduce it ("I'm ..."), or when the
turns next to it introduce, address or thank that person. Anything else
stays "Speaker N". A wrong name is worse than none.

Two checks. The first reads set phrases in code. For wording it does not
know, the model is shown only the places where a name is said near a change
of speaker, and has to point at one; the code then accepts only a label that
place can support.
"""

import json
import re

# Words that may precede a name in the model's answer but not in speech.
TITLES = {
    *("dr", "doctor", "professor", "prof", "sir", "mr", "mrs", "ms", "miss"),
    *("reverend", "rev", "senator", "sen"),
}
# First names that are also ordinary words: only the full name counts.
ORDINARY_WORDS = {
    *("will", "may", "mark", "hope", "art", "frank", "rich", "grace", "bill"),
    *("joy", "rose", "chase", "grant", "drew", "sue", "pat", "jack", "young"),
}
# A shorter turn ("Mhm.", "Yeah, right.") does not take the floor.
MIN_REPLY_WORDS = 3
# How far from the end of a turn a question or an introduction may start.
QUESTION_WORDS = 25
INTRO_WORDS = 80
# A name this close to a change of speaker may be about the person there.
EDGE_FIRST, EDGE_LAST = 12, 40
EXCERPTS_PER_NAME = 8
MAX_CHECKED_NAMES = 10

END = r"[\s.,!?]*$"
SENTENCE_START = r"(?:^|[.?!]\s+)(?:(?:so|and|well|okay|ok|now|all right)\W+)?"
NOT_TWO_PEOPLE = r"(?!'s\b)(?!\W+(?:and|or)\b)"
REPORTED = re.compile(
    r"\b(?:said|says|say|like|goes|went|if|was|thought|think|imagine)\W*$"
)


def _words(name):
    parts = [p.strip(".,'\"()") for p in name.lower().split()]
    while len(parts) > 1 and parts[0] in TITLES:
        parts = parts[1:]
    return [p for p in parts if p]


def _patterns(name):
    """(how the name is said, the words that show it was said) or None."""
    words = _words(name)
    if not words:
        return None
    first, last = re.escape(words[0]), re.escape(words[-1])
    if len(words) == 1:
        return rf"\b{first}\b", rf"\b{first}\b"
    full = rf"\b{first}\s+(?:[\w.'-]+\s+)?{last}\b"
    if words[0] in ORDINARY_WORDS:
        return full, full
    # The surname belongs to the match whenever it is there, so that what
    # follows the name is read from the right place.
    rest = rf"\s+(?:[\w.'-]+\s+)?{last}\b"
    spoken = rf"\b{first}\b(?:{rest}|(?!{rest}))"
    mentions = rf"\b{first}\b"
    if len(words[-1]) >= 4 and words[-1] not in ORDINARY_WORDS:
        mentions += rf"|\b{last}\b"
    return spoken, mentions


def _normalise(text):
    return " ".join(text.lower().replace("’", "'").split())


def _one_letter_off(a, b):
    """One letter changed, added or dropped."""
    if a == b or abs(len(a) - len(b)) > 1:
        return False
    start = 0
    while start < min(len(a), len(b)) and a[start] == b[start]:
        start += 1
    skip_a, skip_b = len(a) >= len(b), len(b) >= len(a)
    return a[start + skip_a :] == b[start + skip_b :]


def _as_heard(text, name):
    """
    Speech-to-text often gets a name one letter wrong. Write it the proposed
    way, for longer words with the same first letter only.
    """
    longer = [
        word for word in _words(name) if len(word) >= 5 and word not in ORDINARY_WORDS
    ]

    def respell(match):
        heard = match[0]
        for word in longer:
            if heard[0] == word[0] and _one_letter_off(heard, word):
                return word
        return heard

    return re.sub(r"\b\w{4,}\b", respell, text)


def _introduces_self(text, spoken):
    intro = rf"\b(?:i'm|i am|im|my name is|my name's)\s+(?:{spoken})(?!'s\b)"
    return any(
        not REPORTED.search(text[max(0, m.start() - 30) : m.start()])
        for m in re.finditer(intro, text)
    )


def _last_words(text, count):
    return " ".join(text.split()[-count:])


def _hands_over(text, spoken):
    """Does this turn end by asking or introducing the person who is next?"""
    name = rf"(?:{spoken})"
    tail = _last_words(text, QUESTION_WORDS)
    opening = SENTENCE_START if re.search(r"[.?!]\s", tail) else ""
    questions = (
        # "... , Theo?" and a bare "Theo?"
        rf"(?:,|[.?!])\s*{name}\s*\?\s*$",
        rf"\b(?:what do you think|what about you|how about you|over to you|"
        rf"go ahead|take it away|your thoughts)\W{{1,3}}{name}{END}",
        # "Theo, how did you ...?"
        rf"{SENTENCE_START}{name},\s[^.?!]*\byou(?:r)?\b[^.?!]*\?\s*$",
        # The same without the comma; inside punctuated text the name has
        # to open the sentence.
        rf"{opening}{name},?\s+(?:what do you|how do you|how did you|do you|can you|"
        rf"could you|would you|will you|won't you|why don't you|you want to|"
        rf"are you|have you|did you|tell us|tell me|what's up|how's it going|"
        rf"go ahead|go first)\b[^.?!]{{0,80}}\??\s*$",
    )
    for pattern in questions:
        for m in re.finditer(pattern, tail):
            if not re.search(r"\b(?:asked|told|said to|ask)\W*$", tail[: m.start()]):
                return True

    tail = _last_words(text, INTRO_WORDS)
    us = r"(?:i'm|i am|we're|we are)"
    now = r"(?:today|this week|in this episode)"
    talking = r"(?:talking|speaking|chatting) (?:to|with)"
    who = rf"(?:(?:dr\.?|professor)\s+)?{name}{NOT_TWO_PEOPLE}"
    introductions = (
        rf"\b(?:my (?:next )?guest(?: {now}| now)? is|"
        rf"joining (?:me|us)(?: {now}| now)?(?: is)?|"
        rf"{us} (?:(?:{now}|now|here) )?joined(?: {now}| now)? by|"
        r"joined (?:today|now|this week) by|"
        rf"{us} here with|"
        rf"(?:and )?with (?:me|us)(?: {now}| now)? is|"
        r"with my (?:colleague|co-?host|guest|producer)|"
        rf"{now},? {us} {talking}|"
        r"please welcome|welcome(?: back)?(?: to the (?:show|program|podcast))?,?)"
        rf"\s+{who}",
        rf"\b{us} {talking} {who},? {now}\b",
        # "Theo, welcome to the show."
        rf"(?<!and ){name},?\s+(?:welcome\b(?! to (?!the))|"
        r"thanks (?:so much )?for (?:being|joining|coming)\b)[^.?!]{0,40}" + END,
        r"\b(?:thanks|thank you)(?: so much)? for (?:being here|being on|"
        rf"joining us|joining me|coming on),?\s+{name}{END}",
        rf"(?<!and ){name} has (?:the|this|our) story{END}",
    )
    return any(re.search(pattern, tail) for pattern in introductions)


def _thanks_previous(text, spoken):
    """Does this turn open by thanking the person who just spoke?"""
    return bool(
        re.search(
            r"^\W*(?:(?:yeah|yes|so|well|wow|okay|ok|all right|alright|great|"
            r"awesome)\W+){0,3}(?:thanks|thank you|great point|good point|"
            r"great question|good question|well said)(?:\W+(?:so|very) much)?"
            rf"\W+(?:{spoken}){NOT_TWO_PEOPLE}",
            text,
        )
    )


def _takes_the_floor(parsed, spoken):
    return [
        (label, text)
        for label, text in parsed
        if len(text.split()) >= MIN_REPLY_WORDS
        or re.search(spoken, text)  # "Thanks, Theo." still counts
    ]


def _talks_about(parsed, label, mentions, show):
    """Does this label say the name? People rarely do that about themselves."""
    said = " ".join(text for other, text in parsed if other == label)
    if show:
        said = said.replace(show.removeprefix("the "), " ")
    return bool(re.search(mentions, said))


def _evidence(parsed, spoken):
    """({labels that introduce themselves}, {label: times pointed at})."""
    own, pointed = set(), {}
    substantial = _takes_the_floor(parsed, spoken)
    own.update(label for label, text in parsed if _introduces_self(text, spoken))
    for (before, asked), (after, reply) in zip(
        substantial, substantial[1:], strict=False
    ):
        if before == after:
            continue
        if _hands_over(asked, spoken):
            pointed[after] = pointed.get(after, 0) + 1
        if _thanks_previous(reply, spoken):
            pointed[before] = pointed.get(before, 0) + 1
    return own, pointed


def verified_names(parsed, proposed, show_name=""):
    """
    parsed: [(label, text)] turns. proposed: {label: name} from the model.
    Returns {label: name} for the pairs the transcript supports. A name may
    move to the label that introduces itself with it; otherwise it must be
    the label the model chose, and the one most often pointed at.
    """
    parsed = [(label, _normalise(text)) for label, text in parsed]
    labels = {label for label, _ in parsed}
    show = _normalise(show_name)
    accepted = {}  # label -> [(name, introduced itself)]
    for name in sorted(set(proposed.values())):
        patterns = _patterns(name)
        if not patterns:
            continue
        spoken, mentions = patterns
        heard = [(label, _as_heard(text, name)) for label, text in parsed]
        own, pointed = _evidence(heard, spoken)
        if own:
            if len(own) == 1:
                accepted.setdefault(own.pop(), []).append((name, True))
            continue
        for label in labels:
            count = pointed.get(label, 0)
            if not count or proposed.get(label) != name:
                continue
            if any(n >= count for other, n in pointed.items() if other != label):
                continue
            if not _talks_about(heard, label, mentions, show):
                accepted.setdefault(label, []).append((name, False))

    names = {}
    for label, found in accepted.items():
        introduced = [name for name, own in found if own]
        choices = introduced or [name for name, _ in found]
        if len(choices) == 1:
            names[label] = choices[0]
    return one_label_each(names)


def one_label_each(names):
    """ "Nora" and "Nora Quill" are the same name: never on two labels."""
    firsts = [_words(name)[0] for name in names.values()]
    return {
        label: name
        for label, name in names.items()
        if firsts.count(_words(name)[0]) == 1
    }


def _excerpt(turns, index, position):
    """The turn with the name, with the end and start of its neighbours."""
    lines = []
    for i in range(max(0, index - 1), min(len(turns), index + 2)):
        label, text = turns[i]
        words = text.split()
        if i < index:
            words = words[-30:]
        elif i > index:
            words = words[:30]
        elif len(words) > 90:
            around = words[max(0, position - 30) : position + 30]
            words = [*words[:20], "...", *around, "...", *words[-20:]]
        lines.append(f"  {label}: {' '.join(words)}")
    return "\n".join(lines)


def excerpts(parsed, names, show_name=""):
    """
    Places where one of `names` is said near a change of speaker, as
    [{"name", "text", "labels": who that place can be evidence for}].
    """
    parsed = [(label, _normalise(text)) for label, text in parsed]
    result = []
    for name in sorted(set(names))[:MAX_CHECKED_NAMES]:
        patterns = _patterns(name)
        if not patterns:
            continue
        spoken = patterns[0]
        turns = _takes_the_floor(
            [(label, _as_heard(text, name)) for label, text in parsed], spoken
        )
        found = []
        for i, (label, text) in enumerate(turns):
            total = len(text.split())
            for match in re.finditer(spoken, text):
                position = len(text[: match.start()].split())
                labels = set()
                # Thanked or answered: the one before. Handed to: the next.
                if position < EDGE_FIRST and i > 0:
                    labels.add(turns[i - 1][0])
                if position >= total - EDGE_LAST and i + 1 < len(turns):
                    labels.add(turns[i + 1][0])
                # A turn counts for its own speaker only by introducing them.
                labels.discard(label)
                if _introduces_self(text, spoken):
                    labels.add(label)
                if labels:
                    text_of = _excerpt(turns, i, position)
                    found.append({"name": name, "text": text_of, "labels": labels})
                    break
        if len(found) > EXCERPTS_PER_NAME:
            found = found[: EXCERPTS_PER_NAME - 3] + found[-3:]
        result += found
    return result


def judged_names(content, parsed, found, show_name=""):
    """
    Read {"Name": {"label": "Speaker 2", "excerpt": 3} | null}. A pair counts
    only if that excerpt is about that name and can support that label.
    """
    match = re.search(r"\{.*\}", content or "", re.DOTALL)
    if not match:
        return {}
    try:
        data = json.loads(match.group(0))
    except json.JSONDecodeError:
        return {}
    parsed = [(label, _normalise(text)) for label, text in parsed]
    show = _normalise(show_name)
    claimed = {}
    for name, answer in data.items():
        if not isinstance(answer, dict):
            continue
        label, number = answer.get("label"), answer.get("excerpt")
        if not isinstance(label, str) or not isinstance(number, int):
            continue
        if not 0 < number <= len(found):
            continue
        excerpt = found[number - 1]
        if excerpt["name"] != name or label not in excerpt["labels"]:
            continue
        spoken, mentions = _patterns(name)
        heard = [(other, _as_heard(text, name)) for other, text in parsed]
        own = any(
            other == label and _introduces_self(text, spoken) for other, text in heard
        )
        if own or not _talks_about(heard, label, mentions, show):
            claimed.setdefault(label, []).append(name)
    return one_label_each(
        {label: names[0] for label, names in claimed.items() if len(names) == 1}
    )
