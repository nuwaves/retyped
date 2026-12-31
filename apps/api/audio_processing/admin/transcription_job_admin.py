from django.contrib import admin

from audio_processing.models import TranscriptionJob


@admin.register(TranscriptionJob)
class TranscriptionJobAdmin(admin.ModelAdmin):
    list_display = (
        "episode",
        "kind",
        "state",
        "attempts",
        "worker",
        "user_requested",
        "llm_deferred",
        "updated_at",
    )
    list_filter = ("state", "kind", "llm_deferred", "user_requested")
    search_fields = ("episode__title", "last_error")
    list_select_related = ("episode",)
    raw_id_fields = ("episode",)
    readonly_fields = ("lease_id", "created_at", "updated_at")
    actions = ["retry"]

    @admin.action(description="Let the worker try these again")
    def retry(self, request, queryset):
        count = queryset.filter(state=TranscriptionJob.STATE_FAILED).update(
            state=TranscriptionJob.STATE_WAITING,
            attempts=0,
            not_before=None,
            last_error="",
        )
        self.message_user(request, f"{count} job(s) can be claimed again.")
