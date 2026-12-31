"""
Hand out transcription work to an outside worker (TRANSCRIPTION_MODE="worker").

The worker pulls: it claims an episode under an expiring lease, renews it, and
submits segments or reports a failure. Queued episodes (new ones and user
requests) come first; the backlog is only offered when none of those is
claimable. A queued episode the worker doesn't finish goes back to Groq; a
backlog episode never does.

Lock order everywhere: the episode row, then its job row.
"""

import logging
import uuid
from datetime import timedelta

from constance import config
from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone

from audio_processing.models.episode import Episode
from audio_processing.models.mixins.audio_chunking import extract_segments
from audio_processing.models.transcription_job import TranscriptionJob as Job
from audio_processing.speaker_names import DIARIZED_SOURCE, diarized_transcript
from audio_processing.transcript_manager import (
    apply_publisher_transcript,
    best_publisher_transcript,
    should_wait_for_publisher,
)
from audio_processing.utils.storage import audio_download_url

logger = logging.getLogger(__name__)

Status = Episode.ProcessingStatus

LEASE_SECONDS = 30 * 60
# The worker fetches right after claiming, so its link needn't last long.
AUDIO_URL_SECONDS = 2 * 60 * 60
RETRY_BACKOFF = timedelta(minutes=10)
# Younger episodes are left to process_recent_episodes_without_transcript,
# which queues them as new ones.
BACKLOG_MIN_AGE = timedelta(days=2)
CLAIM_PAGE = 100
BACKLOG_PUBLISHER_CHECKS_PER_RUN = 50

NO_TRANSCRIPT = Q(transcript__isnull=True) | Q(transcript="")
UNCHECKED_LINKS = ~Q(transcript_links=[]) & Q(
    publisher_transcript_checked_at__isnull=True
)


def worker_mode():
    return config.TRANSCRIPTION_MODE == "worker"


def queue_for_worker(episode, user_requested):
    """Record that a queued episode waits for the worker. Call in a transaction."""
    job = Job.objects.select_for_update().filter(episode=episode).first()
    if job is None:
        job = Job(episode=episode)
    job.kind = Job.KIND_QUEUED
    if job.has_live_lease(timezone.now()):
        # The worker is already on it; don't take that away.
        job.user_requested = job.user_requested or user_requested
    else:
        job.user_requested = user_requested
        job.state = Job.STATE_WAITING
        job.attempts = 0
        job.eligible_at = None
        job.not_before = None
        job.last_error = ""
        job.clear_lease()
    job.llm_deferred = False
    job.save()


def _queued_episodes():
    return Episode.objects.filter(
        NO_TRANSCRIPT,
        processing_status=Status.QUEUED,
        processing_step=Episode.WORKER_PENDING_STEP,
    )


def _backlog_episodes():
    episodes = (
        Episode.objects.filter(NO_TRANSCRIPT)
        .filter(
            Q(release_date__isnull=True)
            | Q(release_date__lt=timezone.now() - BACKLOG_MIN_AGE)
        )
        .exclude(processing_status__in=[Status.QUEUED, Status.RUNNING])
        .exclude(raw_audio_url="")
    )
    if not config.WORKER_BACKLOG_PAUSED_PODCASTS:
        episodes = episodes.filter(podcast__is_active=True)
    return episodes


def _unavailable_jobs():
    """Jobs that rule their episode out of a claim."""
    now = timezone.now()
    return Job.objects.filter(
        Q(state=Job.STATE_LEASED, lease_expires_at__gt=now)
        | Q(state=Job.STATE_FAILED)
        | Q(not_before__gt=now)
        | Q(
            state__in=[Job.STATE_WAITING, Job.STATE_LEASED],
            attempts__gte=config.WORKER_MAX_ATTEMPTS,
        )
    ).values("episode_id")


def claim(worker):
    """Lease the next episode to a worker, or return None."""
    if not worker_mode():
        return None
    queued = (
        _queued_episodes()
        .exclude(pk__in=_unavailable_jobs())
        .order_by(
            # Null (no job yet) counts as not requested.
            F("transcription_job__user_requested").desc(nulls_last=True),
            F("release_date").desc(nulls_last=True),
            "id",
        )
    )
    job = _claim_first(queued, _queued_episodes, Job.KIND_QUEUED, worker)
    if job is None and config.WORKER_BACKLOG_ENABLED:
        backlog = (
            _backlog_episodes()
            .exclude(pk__in=_unavailable_jobs())
            .exclude(UNCHECKED_LINKS)
            .order_by(F("release_date").desc(nulls_last=True), "-id")
        )
        job = _claim_first(backlog, _backlog_episodes, Job.KIND_BACKLOG, worker)
    return job


def _claim_first(candidates, base, kind, worker):
    publishes_cache = {}
    offset = 0
    while True:
        ids = list(
            candidates.values_list("id", flat=True)[offset : offset + CLAIM_PAGE]
        )
        for episode_id in ids:
            leased = _lease(episode_id, base, kind, worker, publishes_cache)
            if leased:
                return leased
        if len(ids) < CLAIM_PAGE:
            return None
        offset += CLAIM_PAGE


def _lease(episode_id, base, kind, worker, publishes_cache):
    with transaction.atomic():
        # Locking the episode (skipping ones another claim holds) and only then
        # reading its job makes sure two workers never lease the same one.
        episode = (
            base()
            .select_for_update(skip_locked=True, of=("self",))
            .filter(pk=episode_id)
            .first()
        )
        if episode is None:
            return None
        job = Job.objects.select_for_update().filter(episode=episode).first()
        if job is None:
            job = Job(episode=episode)
        now = timezone.now()
        if job.state in (Job.STATE_DONE, Job.STATE_FALLBACK):
            job.attempts = 0
        elif (
            job.has_live_lease(now)
            or job.state == Job.STATE_FAILED
            or (job.not_before and job.not_before > now)
            or job.attempts >= config.WORKER_MAX_ATTEMPTS
        ):
            return None
        if episode.transcript_links and not episode.publisher_transcript_checked_at:
            return None
        if kind == Job.KIND_BACKLOG:
            job.user_requested = False
            job.eligible_at = None
        if not job.user_requested and should_wait_for_publisher(
            episode, now, publishes_cache
        ):
            return None
        job.kind = kind
        job.state = Job.STATE_LEASED
        job.lease_id = uuid.uuid4().hex
        job.lease_expires_at = now + timedelta(seconds=LEASE_SECONDS)
        job.worker = worker
        job.attempts += 1
        job.eligible_at = job.eligible_at or now
        job.not_before = None
        job.save()
    audio_url = audio_download_url(
        episode.s3_audio_url, AUDIO_URL_SECONDS
    ) or episode.clean_url(episode.raw_audio_url)
    claimed = {
        "job_id": job.pk,
        "lease_id": job.lease_id,
        "lease_seconds": LEASE_SECONDS,
        "kind": kind,
        "episode_id": episode.pk,
        "audio_url": audio_url,
        "duration_seconds": (
            int(episode.duration.total_seconds()) if episode.duration else None
        ),
    }
    if _labels_speakers(kind):
        claimed["diarize"] = True
    return claimed


def _labels_speakers(kind):
    """Backlog episodes keep the LLM script: diarizing them takes too long."""
    return kind == Job.KIND_QUEUED and config.SPEAKER_DIARIZATION_ENABLED


def renew(job_id, lease_id):
    now = timezone.now()
    return bool(
        Job.objects.filter(pk=job_id, state=Job.STATE_LEASED, lease_id=lease_id).update(
            lease_expires_at=now + timedelta(seconds=LEASE_SECONDS), updated_at=now
        )
    )


def _lock(job_id):
    """Lock a job and its episode. Call in a transaction."""
    episode_id = (
        Job.objects.filter(pk=job_id).values_list("episode_id", flat=True).first()
    )
    episode = Episode.objects.select_for_update().filter(pk=episode_id).first()
    if episode is None:
        return None, None
    return episode, Job.objects.select_for_update().filter(pk=job_id).first()


def _is_pending(episode):
    return (
        episode.processing_status == Status.QUEUED
        and episode.processing_step == Episode.WORKER_PENDING_STEP
    )


def _set_step(episode, step):
    episode.processing_step = step
    episode.save(update_fields=["processing_step", "updated_at"])


def start_workflow(episode):
    """
    Queue the workflow once this transaction commits. The step marks it as not
    yet taken by the broker, so maintain() publishes it again after an outage.
    """
    _set_step(episode, Episode.PUBLISH_PENDING_STEP)
    # robust: the transcript is saved by now, so a broker error must not turn
    # the worker's accepted submit into a 500.
    transaction.on_commit(lambda: publish_workflow(episode.pk), robust=True)


def _unpublished_episodes():
    return Episode.objects.filter(
        processing_status=Status.QUEUED,
        processing_step=Episode.PUBLISH_PENDING_STEP,
    )


def publish_workflow(episode_id):
    """Send a marked workflow to the broker; the marker stays if that fails."""
    from audio_processing.tasks.episode_tasks import process_complete_workflow

    with transaction.atomic():
        # The lock keeps two publishers from both sending it: the second waits,
        # then no longer finds the marker.
        episode = (
            _unpublished_episodes()
            .select_for_update(of=("self",))
            .filter(pk=episode_id)
            .first()
        )
        if episode is None:
            return
        process_complete_workflow.delay(episode_id)
        # An update rather than a save: the run may have moved the step on.
        Episode.objects.filter(
            pk=episode_id, processing_step=Episode.PUBLISH_PENDING_STEP
        ).update(processing_step="", updated_at=timezone.now())


def _index(episode):
    try:
        episode.index_to_search()
    except Exception as e:
        logger.error(f"Failed to index episode {episode.pk}: {e}")


def submit(job_id, lease_id, segments, model_name):
    """
    Save a worker's transcript. segments are already validated.
    Returns "accepted", "duplicate", or None when the lease no longer counts.
    """
    # One label (or None) for each segment extract_segments keeps.
    labels = [s.get("speaker") for s in segments if s["text"].strip()]
    segments = extract_segments({"segments": segments})
    with transaction.atomic():
        episode, job = _lock(job_id)
        if job is None or job.lease_id != lease_id:
            return None
        if job.state == Job.STATE_DONE:
            return "duplicate"
        # A lapsed lease still counts while nobody else has the job. FAILED
        # keeps its lease_id only when maintain() gave up on an expired lease.
        if job.state not in (Job.STATE_LEASED, Job.STATE_FAILED):
            return None
        pending = _is_pending(episode)
        if episode.transcript:
            job.state = Job.STATE_WAITING
            job.clear_lease()
            job.save()
            if pending:
                start_workflow(episode)
            return None
        if job.kind == Job.KIND_QUEUED and not pending:
            return None
        if job.kind == Job.KIND_BACKLOG and episode.processing_status in (
            Status.QUEUED,
            Status.RUNNING,
        ):
            return None

        transcript = " ".join(segment["text"] for segment in segments)
        source = ""
        # Labels count only when every piece of text has one.
        if _labels_speakers(job.kind) and all(labels):
            segments = [
                {**segment, "speaker": speaker}
                for segment, speaker in zip(segments, labels, strict=True)
            ]
            # With one speaker there are no turns to keep.
            if len(set(labels)) > 1:
                transcript = diarized_transcript(segments)
                source = DIARIZED_SOURCE
        episode.transcript = transcript
        episode.transcript_segments = segments
        episode.transcript_source = source
        episode.save(
            update_fields=[
                "transcript",
                "transcript_segments",
                "transcript_source",
                "updated_at",
            ]
        )
        run_llm = job.kind == Job.KIND_QUEUED or config.WORKER_BACKLOG_LLM_STEPS
        job.state = Job.STATE_DONE
        job.completed_at = timezone.now()
        job.model_name = model_name
        job.llm_deferred = not run_llm
        job.save()
        if job.kind == Job.KIND_QUEUED:
            start_workflow(episode)
        elif run_llm:
            episode.processing_status = Status.QUEUED
            episode.processing_queued_at = timezone.now()
            episode.error = None
            episode.save(
                update_fields=["processing_status", "processing_queued_at", "error"]
            )
            start_workflow(episode)
        else:
            transaction.on_commit(lambda: _index(episode))
    return "accepted"


def _fall_back(episode, job):
    """Send a queued episode back to Groq. Call with both rows locked."""
    job.state = Job.STATE_FALLBACK
    job.clear_lease()
    job.save()
    if not _is_pending(episode):
        return
    logger.warning(f"Episode {episode.pk} goes to Groq instead of the worker")
    if job.user_requested or config.TRANSCRIPTION_MODE == "realtime":
        start_workflow(episode)
    else:
        _set_step(episode, Episode.BATCH_PENDING_STEP)


def fail(job_id, lease_id, error, release):
    """
    Handle a worker giving up a job. release=True (shutting down) does not use
    up an attempt. Returns what happens next, or None for a stale lease.
    """
    with transaction.atomic():
        episode, job = _lock(job_id)
        if job is None or job.lease_id != lease_id or job.state != Job.STATE_LEASED:
            return None
        job.clear_lease()
        job.last_error = error
        job.state = Job.STATE_WAITING
        outcome = "retry"
        if release:
            job.attempts = max(0, job.attempts - 1)
            outcome = "released"
        elif job.attempts >= config.WORKER_MAX_ATTEMPTS:
            if job.kind == Job.KIND_QUEUED:
                _fall_back(episode, job)
                return "fallback"
            job.state = Job.STATE_FAILED
            outcome = "failed"
        else:
            job.not_before = timezone.now() + RETRY_BACKOFF * job.attempts
        job.save()
    return outcome


def maintain():
    """
    Run before each Groq batch run: publisher transcripts first, then the
    fallback for episodes the worker hasn't finished in time. With the mode
    switched away from "worker", hand every waiting episode back.
    """
    for episode_id in list(_unpublished_episodes().values_list("id", flat=True)):
        try:
            publish_workflow(episode_id)
        except Exception:
            logger.exception(f"Could not queue episode {episode_id}; will retry")

    if not worker_mode():
        for episode_id in list(
            Episode.objects.filter(
                processing_status=Status.QUEUED,
                processing_step=Episode.WORKER_PENDING_STEP,
            ).values_list("id", flat=True)
        ):
            _hand_back(episode_id)
        return

    publishes_cache = {}
    pending = Episode.objects.filter(
        processing_status=Status.QUEUED,
        processing_step=Episode.WORKER_PENDING_STEP,
    )
    for episode in list(pending.select_related("podcast")):
        try:
            _maintain_one(episode, publishes_cache)
        except Exception:
            logger.exception(f"Worker upkeep failed for episode {episode.pk}")

    Job.objects.filter(
        kind=Job.KIND_BACKLOG,
        state=Job.STATE_LEASED,
        lease_expires_at__lte=timezone.now(),
        attempts__gte=config.WORKER_MAX_ATTEMPTS,
    ).update(state=Job.STATE_FAILED, updated_at=timezone.now())

    if config.WORKER_BACKLOG_ENABLED:
        unchecked = _backlog_episodes().filter(UNCHECKED_LINKS)
        for episode in list(
            unchecked.order_by(F("release_date").desc(nulls_last=True))[
                :BACKLOG_PUBLISHER_CHECKS_PER_RUN
            ]
        ):
            _check_publisher(episode)


def _check_publisher(episode):
    """
    Use the publisher's transcript if it is usable. Returns True if the episode
    now has a transcript. An error counts as checked, so one bad episode can't
    hold up the others or its own transcription.
    """
    try:
        transcript = best_publisher_transcript(episode)
        if transcript:
            apply_publisher_transcript(episode, transcript, only_if_missing=True)
            return True
    except Exception:
        logger.exception(f"Publisher transcript check failed for episode {episode.pk}")
    episode.publisher_transcript_checked_at = timezone.now()
    episode.save(update_fields=["publisher_transcript_checked_at"])
    return False


def _hand_back(episode_id):
    with transaction.atomic():
        episode = Episode.objects.select_for_update().filter(pk=episode_id).first()
        if episode is None or not _is_pending(episode):
            return
        job = Job.objects.select_for_update().filter(episode=episode).first()
        if job:
            job.state = Job.STATE_FALLBACK
            job.clear_lease()
            job.save()
        if config.TRANSCRIPTION_MODE == "batch" and not episode.transcript:
            _set_step(episode, Episode.BATCH_PENDING_STEP)
        else:
            start_workflow(episode)


def _maintain_one(episode, publishes_cache):
    # Downloads happen here, outside any lock.
    if (
        not episode.transcript
        and episode.transcript_links
        and not episode.publisher_transcript_checked_at
        and _check_publisher(episode)
    ):
        return
    with transaction.atomic():
        locked = (
            Episode.objects.select_for_update(of=("self",))
            .filter(pk=episode.pk)
            .first()
        )
        if locked is None or not _is_pending(locked):
            return
        if locked.transcript:
            start_workflow(locked)
            return
        job = Job.objects.select_for_update().filter(episode=locked).first()
        if job is None:
            job = Job.objects.create(episode=locked, kind=Job.KIND_QUEUED)
        now = timezone.now()
        if job.eligible_at is None:
            if not job.user_requested and should_wait_for_publisher(
                locked, now, publishes_cache
            ):
                return
            job.eligible_at = now
            job.save(update_fields=["eligible_at", "updated_at"])
        hours = (
            config.WORKER_USER_REQUEST_FALLBACK_HOURS
            if job.user_requested
            else config.WORKER_GROQ_FALLBACK_HOURS
        )
        live = job.has_live_lease(now)
        waited = now - job.eligible_at
        late = hours > 0 and waited >= timedelta(hours=hours)
        if late and live:
            # Let a transcription that is still being renewed finish, up to a cap.
            grace = config.WORKER_FALLBACK_LEASE_GRACE_HOURS
            late = waited >= timedelta(hours=hours + grace)
        exhausted = job.attempts >= config.WORKER_MAX_ATTEMPTS and not live
        if late or exhausted:
            _fall_back(locked, job)
