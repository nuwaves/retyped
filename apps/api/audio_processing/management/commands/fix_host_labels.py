"""Name the host in speaker scripts that label them just "Host". No AI calls.

Only shows with exactly one host in Podcast.hosts are changed: "Host" at the
start of a turn, and quotes attributed to "Host", get that name. Episodes where
the name is already a label, or other labels suggest several hosts, are
reported and left alone.

Nothing is written without --apply.

Usage:
    python manage.py fix_host_labels                      # dry run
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

# "Host:", "**Host:**" or "**Host**:" opening a line.
HOST_TURN = re.compile(
    r"^([ \t]*\*\*)Host(?=:\*\*|\*\*:)|^([ \t]*)Host(?=:)", re.MULTILINE
)
# Any label opening a line, bold or not.
LABEL = re.compile(r"^[ \t]*(?:\*\*)?([^:*\n]{1,60}?)(?:\*\*)?:", re.MULTILINE)
HOST_WORD = re.compile(r"\b(co-?)?hosts?\b", re.IGNORECASE)


class Command(BaseCommand):
    help = 'Replace "Host" labels with the show\'s host (dry run unless --apply)'

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="Write the changes")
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

        quoted = Quote.objects.filter(speaker="Host").values("episode_id")
        episodes = Episode.objects.filter(
            Q(script_transcript__contains="Host") | Q(pk__in=quoted)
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
                script = episode.script_transcript or ""
                turns = len(HOST_TURN.findall(script))
                quote_ids = list(
                    episode.quotes.filter(speaker="Host")
                    .order_by("id")
                    .values_list("id", flat=True)
                )
                if not turns and not quote_ids:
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
                    f"turns={turns} | quotes={len(quote_ids)}"
                )
                reason = self._skip_reason(episode, hosts, script)
                if reason:
                    skipped += 1
                    self.stdout.write(f"SKIP {line}: {reason}")
                    continue

                changed += 1
                self.stdout.write(line)
                if options["apply"]:
                    self._rename(episode, hosts[0], script, turns, quote_ids)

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

    def _skip_reason(self, episode, hosts, script):
        if len(hosts) > 1:
            return f"{len(hosts)} hosts listed, can't tell which one is speaking"
        if episode.processing_status == Episode.ProcessingStatus.RUNNING:
            return "being processed now, run again later"
        labels = {label.strip() for label in LABEL.findall(script)} - {"Host"}
        several = sorted(label for label in labels if HOST_WORD.search(label))
        if several:
            return f"labels suggest several hosts: {', '.join(several)}"
        words = hosts[0].split()
        own = {hosts[0].casefold(), words[0].casefold(), words[-1].casefold()}
        taken = sorted(label for label in labels if label.casefold() in own)
        if taken:
            return f"the host is already a label: {', '.join(taken)}"
        return None

    def _rename(self, episode, name, script, turns, quote_ids):
        # update_fields: plain writes, nothing is queued. The search index is
        # built from the raw transcript, not the script, so it needs no update.
        if turns:
            episode.script_transcript = HOST_TURN.sub(
                lambda match: (match[1] or match[2] or "") + name, script
            )
            episode.save(update_fields=["script_transcript", "updated_at"])
        Quote.objects.filter(pk__in=quote_ids).update(
            speaker=name, updated_at=timezone.now()
        )
        self.stdout.write(
            f'  changed "Host" -> "{name}" ({turns} turn label(s); none said '
            f'"{name}" before); quote ids: '
            f"{', '.join(map(str, quote_ids)) or 'none'}"
        )
