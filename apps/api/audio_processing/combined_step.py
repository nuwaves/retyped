"""
The database side of the combined calls (see combined_analysis): gather what it
needs from an episode and store the fields that passed validation.
"""

import logging

from billiard.exceptions import SoftTimeLimitExceeded
from constance import config
from django.conf import settings

from audio_processing import combined_analysis
from audio_processing.utils.llm import post_chat_completion

logger = logging.getLogger(__name__)


def run(episode):
    """
    {field: value} for the fields the two combined calls got right. Empty when
    they could not be made, so every step runs on its own. Only Celery's soft
    time limit is raised.
    """
    from audio_processing.models.topic import Topic

    if not getattr(settings, "LLM_API_KEY", ""):
        return {}
    try:
        model = config.COMBINED_CALL_MODEL
        podcast = episode.podcast
        result = combined_analysis.analyze(
            episode.transcript,
            complete=lambda data: post_chat_completion(
                data, label=f"Combined request ({model})"
            ),
            model=model,
            reasoning_effort=config.COMBINED_CALL_REASONING_EFFORT,
            tags=episode._get_available_tags() or [],
            topics=Topic.prompt_list(Topic.objects.all()),
            topic_text=Topic.episode_text(episode),
            podcast_name=podcast.name,
            episode_title=episode.title or "",
            podcast_description=podcast.description,
            episode_description=episode.description,
            reraise=(SoftTimeLimitExceeded,),
        )
        # The calls take minutes. Some later steps save the whole episode, so
        # pick up a publisher transcript that arrived meanwhile.
        episode.refresh_from_db(fields=["transcript", "transcript_source"])
    except SoftTimeLimitExceeded:
        raise
    except Exception:
        logger.exception(f"Combined calls broke for episode {episode.id}")
        return {}
    if result.errors:
        logger.warning(
            f"Combined calls for episode {episode.id}, redoing: {result.errors}"
        )
    return result.values


def apply_tags(episode, ids):
    from audio_processing.models.tag import Tag

    tags = list(Tag.objects.filter(id__in=ids))
    episode.tags.add(*tags)
    return [tag.id for tag in tags]


def apply_summary(episode, summary):
    episode.summary = summary
    episode.save(update_fields=["summary", "updated_at"])
    return summary


def apply_entities(episode, items):
    from audio_processing.models.entity import Entity

    entities = [Entity.objects.get_or_create(**item)[0] for item in items]
    episode.entities.add(*entities)
    return entities


def quotes(episode, items):
    """
    The episode's quotes. A rerun keeps the ones it has: a second pass picks
    them differently, so adding its picks would pile up near-duplicates.
    items is None when the combined calls' quotes did not pass.
    """
    existing = list(episode.quotes.all())
    if existing:
        return existing
    if items is None:
        return episode.extract_quotes()
    return episode._create_quote_objects(
        [{**item, "speaker": item["speaker"] or ""} for item in items]
    )


def apply_topic(episode, topic_id):
    """The Topic added, or None when the model said none fits."""
    from audio_processing.models.topic import Topic

    topic = Topic.objects.filter(id=topic_id).first()
    if topic:
        episode.topics.add(topic)
    return topic
