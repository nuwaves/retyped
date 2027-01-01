"""Name the host in speaker scripts that label them just "Host". No AI calls.

Only shows with exactly one host in Podcast.hosts are changed: "Host" at the
start of a turn, and quotes attributed to "Host", get that name. Anything less
certain is reported and left alone.

A turn starts a paragraph, or, in a script written one turn per line, a line.
In the latter a line of dialogue that happens to start "Host:" looks the same
as a turn; --show prints the start of every line that would change.

Nothing is written without --apply.

Usage:
    python manage.py fix_host_labels                      # dry run
    python manage.py fix_host_labels --podcast david-senra --show
    python manage.py fix_host_labels --podcast david-senra --apply
    python manage.py fix_host_labels --episode 123        # id or slug
    python manage.py fix_host_labels --unset              # shows with no hosts set
"""

import re
from collections import Counter

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from audio_processing.models import Episode, Podcast, Quote
from audio_processing.models.podcast import SEVERAL_PEOPLE
from audio_processing.speaker_names import has_speaker_turns

# "Host:", "**Host:**" or "**Host**:" exactly; the only form changed mid-script.
EXACT_HOST = re.compile(r"^([ \t]*\*\*)Host(?=:\*\*|\*\*:)|^([ \t]*)Host(?=:)")
# Other case, a space before the colon, a leading BOM or non-breaking space:
# changed only where a paragraph starts.
NEAR_HOST = re.compile(
    r"^([\s\ufeff]*\*\*)(?i:host)(?=:\*\*|\*\*:)|^([\s\ufeff]*)(?i:host)[ \t\xa0]*(?=:)"
)
# Anything else that reads as a Host label ("- Host:", "[00:01] Host:",
# "Host (David):", ...): never changed, and the episode is skipped.
ODD_HOST = re.compile(
    r"^[\s\ufeff]*"
    r"(?:(?:[-+>#•*_~]|\d+[.)]|\[[^\]]*\]|\([^)]*\)|\d+(?::\d\d)+)\s*)*"
    r"(?:the\s+)?host[\s*_~]*(?:(?:\([^)]*\)|\[[^\]]*\])[\s*_~]*)?[:：]",
    re.IGNORECASE,
)
# Markup and timestamps ahead of a label, then the label.
ANY_LABEL = re.compile(
    r"^[\s\ufeff]*"
    r"(?:(?:[-+>#•*_~]|\[[^\]]*\]|\([^)]*\)|\d+(?::\d\d)+)\s*)*"
    r"([^:\n]{1,60}?):"
)
HOST_WORD = re.compile(r"\b(co-?)?hosts?\b", re.IGNORECASE)
# A quote speaker that means "Host" but isn't exactly that.
ODD_SPEAKER = re.compile(r"^[\W_]*(?:the[\s_]+)?host[\W_]*$", re.IGNORECASE)
# Narrows the scripts loaded to those with something like a Host label.
MAYBE_HOST_LABEL = "host[\\s\xa0*_~]*(\\([^)]*\\)|\\[[^]]*\\])?[\\s\xa0*_~]*[:：]"
SHOWN_WORDS = 8
NAME_SUFFIXES = {"jr", "sr", "ii", "iii", "iv", "phd", "md"}


class Script:
    """The Host labels and other speaker labels found in a speaker script."""

    def __init__(self, text, paragraphs_only):
        self.lines = text.split("\n")
        self.turns = {}  # line number -> the match to replace
        self.inside_turn = []  # "Host:" lines that aren't the start of a turn
        self.odd = []  # Host labels in a form we don't rewrite
        self.labels = set()  # every other label
        self.speakers = set()  # other labels that start a turn

        starts = [
            number == 0 or not self.lines[number - 1].strip()
            for number in range(len(self.lines))
        ]
        labelled = [n for n, line in enumerate(self.lines) if ANY_LABEL.match(line)]
        # One turn per line if most labels don't follow a blank line.
        after_blank = sum(starts[n] for n in labelled[1:])
        per_line = not paragraphs_only and after_blank * 2 < len(labelled[1:])

        for number, line in enumerate(self.lines):
            exact = EXACT_HOST.match(line)
            near = exact or NEAR_HOST.match(line)
            if exact and (starts[number] or per_line):
                self.turns[number] = exact
            elif exact:
                self.inside_turn.append(number)
            elif near and starts[number]:
                self.turns[number] = near
            elif near or ODD_HOST.match(line):
                self.odd.append(line.strip(" \t\r\ufeff\xa0")[:30])
            elif label := ANY_LABEL.match(line):
                name = " ".join(label[1].strip(" \t*_~").split())
                self.labels.add(name)
                if starts[number] or per_line:
                    self.speakers.add(name.casefold())

    def renamed(self, name):
        lines = list(self.lines)
        for number, match in self.turns.items():
            prefix = match[1] or match[2] or ""
            lines[number] = prefix + name + lines[number][match.end() :]
        return "\n".join(lines)

    def preview(self, number):
        words = self.lines[number].split()
        more = " ..." if len(words) > SHOWN_WORDS else ""
        return f"line {number + 1}: {' '.join(words[:SHOWN_WORDS])}{more}"


def name_words(text):
    return set(re.findall(r"[^\W\d_]+(?:['’-]\w+)*", text.casefold()))


class Command(BaseCommand):
    help = 'Replace "Host" labels with the show\'s host (dry run unless --apply)'

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="Write the changes")
        parser.add_argument(
            "--show", action="store_true", help="Print the start of each changed line"
        )
        parser.add_argument(
            "--episode", action="append", default=[], help="Id or slug (repeatable)"
        )
        parser.add_argument(
            "--podcast", action="append", default=[], help="Id or slug (repeatable)"
        )
        parser.add_argument(
            "--unset",
            action="store_true",
            help='Only list shows with no hosts that have "Host" episodes',
        )

    def handle(self, *args, **options):
        if options["unset"] and options["apply"]:
            raise CommandError("--unset only lists; it can't be used with --apply")

        quoted = Quote.objects.filter(speaker__icontains="host").values("episode_id")
        episodes = Episode.objects.filter(
            Q(script_transcript__contains="Host")
            | Q(script_transcript__iregex=MAYBE_HOST_LABEL)
            | Q(pk__in=quoted)
        )
        if options["episode"]:
            episodes = episodes.filter(
                pk__in=self._ids(Episode, options["episode"], "episode")
            )
        if options["podcast"]:
            episodes = episodes.filter(
                podcast_id__in=self._ids(Podcast, options["podcast"], "podcast")
            )
        ids = list(
            episodes.order_by("podcast__name", "-release_date", "-id").values_list(
                "id", flat=True
            )
        )

        unset = Counter()
        changed = skipped = 0
        for episode_id in ids:
            with transaction.atomic():
                rows = Episode.objects.select_related("podcast")
                if options["apply"]:
                    rows = rows.select_for_update(of=("self",))
                episode = rows.get(pk=episode_id)
                script = Script(
                    episode.script_transcript or "", has_speaker_turns(episode)
                )
                quote_ids, odd_quotes = [], []
                for pk, speaker in episode.quotes.order_by("id").values_list(
                    "id", "speaker"
                ):
                    if speaker == "Host":
                        quote_ids.append(pk)
                    elif speaker and ODD_SPEAKER.match(speaker):
                        odd_quotes.append((pk, speaker))
                found = script.turns or script.inside_turn or script.odd
                if not (found or quote_ids or odd_quotes):
                    continue

                podcast = episode.podcast
                hosts = podcast.host_names
                if not hosts:
                    unset[podcast] += 1
                    continue
                if options["unset"]:
                    continue

                line = (
                    f"{podcast.name} | {episode.title} | id={episode.id} | "
                    f"turns={len(script.turns)} | quotes={len(quote_ids)}"
                )
                reason = self._skip_reason(
                    episode, hosts, script, quote_ids, odd_quotes
                )
                if reason:
                    skipped += 1
                    self.stdout.write(f"SKIP {line}: {reason}")
                    continue

                changed += 1
                self.stdout.write(f'{line} | "Host" -> "{hosts[0]}"')
                self._notes(script, odd_quotes)
                if options["show"]:
                    for number in script.turns:
                        self.stdout.write(f"    {script.preview(number)}")
                if options["apply"]:
                    self._rename(episode, hosts[0], script, quote_ids)

        if options["unset"]:
            self.stdout.write('Shows with no hosts set and episodes labelled "Host":')
            for podcast, count in unset.most_common():
                self.stdout.write(
                    f"  {podcast.name} ({podcast.slug}): {count} episode(s)"
                )
            self.stdout.write(f"{len(unset)} show(s), {sum(unset.values())} episode(s)")
            return

        verb = "changed" if options["apply"] else "would change"
        self.stdout.write(f"Done: {verb} {changed} episode(s), skipped {skipped}")
        if unset:
            self.stdout.write(
                f"{sum(unset.values())} episode(s) on {len(unset)} show(s) with no "
                "hosts set were left alone (list them with --unset)"
            )
        if not options["apply"]:
            self.stdout.write("Dry run: nothing written. Re-run with --apply.")

    def _ids(self, model, values, what):
        ids = []
        for value in values:
            match = Q(pk=int(value)) if value.isdecimal() else Q(slug=value)
            found = model.objects.filter(match).values_list("pk", flat=True).first()
            if found is None:
                raise CommandError(f"No {what} with id or slug {value!r}")
            ids.append(found)
        return ids

    def _skip_reason(self, episode, hosts, script, quote_ids, odd_quotes):
        if len(hosts) > 1:
            return f"{len(hosts)} hosts listed, can't tell which one is speaking"
        name = hosts[0]
        if re.search(SEVERAL_PEOPLE, name) or ":" in name:
            return (
                f"the hosts entry \"{name}\" isn't one person's name, fix it in admin"
            )
        if episode.processing_status == Episode.ProcessingStatus.RUNNING:
            return "being processed now, run again later"
        if script.odd:
            shown = ", ".join(repr(label) for label in script.odd[:3])
            return f"unrecognised Host labels: {shown}"
        several = sorted(label for label in script.labels if HOST_WORD.search(label))
        if several:
            return f"labels suggest several hosts: {', '.join(several)}"
        if script.turns:
            words = name.split()
            while len(words) > 1 and words[-1].strip(".,").casefold() in NAME_SUFFIXES:
                words.pop()
            ends = name_words(words[0]) | name_words(words[-1])
            taken = sorted(x for x in script.labels if name_words(x) & ends)
            if taken:
                return (
                    "the host is already a label, or shares a name with one: "
                    f"{', '.join(taken)}"
                )
        elif quote_ids:
            if script.inside_turn:
                return '"Host:" appears inside a turn, can\'t tell who is speaking'
            if name.casefold() not in script.speakers:
                return f'only quotes say "Host" and the script doesn\'t name {name}'
        elif odd_quotes:
            speakers = ", ".join(repr(speaker) for _, speaker in odd_quotes)
            return f"unrecognised Host quote speaker(s): {speakers}"
        else:
            return '"Host:" only appears inside a turn'
        return None

    def _notes(self, script, odd_quotes):
        for number in script.inside_turn:
            self.stdout.write(f"  left alone, inside a turn: {script.preview(number)}")
        for pk, speaker in odd_quotes:
            self.stdout.write(
                f"  left alone, unrecognised Host quote speaker: {speaker!r} (id {pk})"
            )

    def _rename(self, episode, name, script, quote_ids):
        # update_fields: plain writes, nothing is queued. The search index is
        # built from the raw transcript, not the script, so it needs no update.
        if script.turns:
            episode.script_transcript = script.renamed(name)
            episode.save(update_fields=["script_transcript", "updated_at"])
        Quote.objects.filter(pk__in=quote_ids).update(
            speaker=name, updated_at=timezone.now()
        )
        self.stdout.write(
            f'  changed "Host" -> "{name}" ({len(script.turns)} turn label(s)); '
            f"quote ids: {', '.join(map(str, quote_ids)) or 'none'}"
        )
