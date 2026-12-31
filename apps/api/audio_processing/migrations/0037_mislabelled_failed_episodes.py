from django.db import migrations


def mark_complete_episodes_done(apps, schema_editor):
    """
    0030 marked every episode with an error and no processing_completed_at as
    failed. Those with a transcript and a summary, and no sign of a run since,
    were in fact processed. A queryset update leaves updated_at alone and runs
    no signals, indexing or processing; error is kept.
    """
    Episode = apps.get_model("audio_processing", "Episode")
    Episode.objects.filter(
        processing_status="failed",
        processing_started_at__isnull=True,
        processing_queued_at__isnull=True,
        transcript__gt="",
        summary__gt="",
    ).update(processing_status="done")


class Migration(migrations.Migration):
    dependencies = [("audio_processing", "0036_transcriptionjob")]

    operations = [
        migrations.RunPython(mark_complete_episodes_done, migrations.RunPython.noop),
    ]
