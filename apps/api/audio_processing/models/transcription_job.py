from django.db import models

from audio_processing.models.episode import Episode


class TranscriptionJob(models.Model):
    """An episode's state with the outside transcription worker (mt1)."""

    KIND_QUEUED = "queued"
    KIND_BACKLOG = "backlog"
    KIND_CHOICES = [(KIND_QUEUED, "Queued"), (KIND_BACKLOG, "Backlog")]

    STATE_WAITING = "waiting"
    STATE_LEASED = "leased"
    STATE_DONE = "done"
    STATE_FAILED = "failed"
    STATE_FALLBACK = "fallback"
    STATE_CHOICES = [
        (STATE_WAITING, "Waiting"),
        (STATE_LEASED, "Leased"),
        (STATE_DONE, "Done"),
        (STATE_FAILED, "Failed"),
        (STATE_FALLBACK, "Sent to Groq"),
    ]

    # No database constraint: after a rollback to code without this model,
    # deleting an episode must still work.
    episode = models.OneToOneField(
        Episode,
        on_delete=models.CASCADE,
        related_name="transcription_job",
        db_constraint=False,
    )
    kind = models.CharField(max_length=8, choices=KIND_CHOICES)
    state = models.CharField(
        max_length=8, choices=STATE_CHOICES, default=STATE_WAITING, db_index=True
    )
    user_requested = models.BooleanField(default=False)
    eligible_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the worker could first take it; the Groq fallback clock",
    )
    lease_id = models.CharField(max_length=32, blank=True, default="")
    lease_expires_at = models.DateTimeField(null=True, blank=True)
    worker = models.CharField(max_length=64, blank=True, default="")
    attempts = models.PositiveSmallIntegerField(default=0)
    not_before = models.DateTimeField(null=True, blank=True)
    last_error = models.TextField(blank=True, default="")
    model_name = models.CharField(max_length=128, blank=True, default="")
    completed_at = models.DateTimeField(null=True, blank=True)
    llm_deferred = models.BooleanField(
        default=False,
        db_index=True,
        help_text="Transcript saved without the LLM steps; a later backfill can run them",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"Episode {self.episode_id}: {self.kind} {self.state}"

    def has_live_lease(self, now):
        return bool(
            self.state == self.STATE_LEASED
            and self.lease_expires_at
            and self.lease_expires_at > now
        )

    def clear_lease(self):
        self.lease_id = ""
        self.lease_expires_at = None
