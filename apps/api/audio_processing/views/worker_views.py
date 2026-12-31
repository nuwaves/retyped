"""
The transcription worker's endpoints (see worker_queue). Plain Django views:
they accept only the worker's own bearer token, and that token works nowhere
else.
"""

import hmac
import json
from functools import wraps

from django.conf import settings
from django.http import HttpResponse, JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from audio_processing import worker_queue

MIN_TOKEN_LENGTH = 32
# Under Django's own 2.5 MB limit; a five hour transcript is about 0.5 MB.
MAX_BODY_BYTES = 2_000_000
MAX_SEGMENTS = 20_000
MAX_SEGMENT_CHARS = 20_000
MAX_SECONDS = 24 * 60 * 60
MAX_SPEAKERS = 20


class BadRequest(ValueError):
    pass


def _error(status, detail):
    return JsonResponse({"detail": detail}, status=status)


def worker_endpoint(view):
    post_only = require_POST(view)

    @csrf_exempt
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        token = settings.WORKER_API_TOKEN
        if len(token) < MIN_TOKEN_LENGTH:
            return _error(404, "Not found.")
        scheme, _, supplied = request.META.get("HTTP_AUTHORIZATION", "").partition(" ")
        if scheme.lower() != "bearer" or not hmac.compare_digest(
            supplied.encode("utf-8", "replace"), token.encode("utf-8")
        ):
            return _error(401, "Invalid token.")
        try:
            length = int(request.META.get("CONTENT_LENGTH") or 0)
        except ValueError:
            return _error(400, "Bad Content-Length.")
        if length > MAX_BODY_BYTES:
            return _error(413, "Body too large.")
        try:
            return post_only(request, *args, **kwargs)
        except BadRequest as e:
            return _error(400, str(e))

    return wrapped


def _body(request):
    try:
        data = json.loads(request.body)
    except (ValueError, RecursionError):
        raise BadRequest("Body must be JSON.") from None
    if not isinstance(data, dict):
        raise BadRequest("Body must be a JSON object.")
    return data


def _text(value, limit):
    """A string safe to store, cut to limit."""
    if not isinstance(value, str):
        return ""
    return value[:limit].replace("\x00", "").encode("utf-8", "replace").decode()


def _lease_id(data):
    lease_id = _text(data.get("lease_id"), 64)
    if not lease_id:
        raise BadRequest("lease_id is required.")
    return lease_id


def _segments(value):
    if not isinstance(value, list) or not 0 < len(value) <= MAX_SEGMENTS:
        raise BadRequest(f"segments must be a list of 1 to {MAX_SEGMENTS}.")
    segments = []
    previous = 0
    spoken = False
    for item in value:
        if not isinstance(item, dict):
            raise BadRequest("Each segment must be an object.")
        start, end, text = item.get("start"), item.get("end"), item.get("text")
        # type() rather than isinstance: true is not a time. The comparisons
        # also reject NaN and infinity.
        if type(start) not in (int, float) or type(end) not in (int, float):
            raise BadRequest("start and end must be numbers.")
        if not (previous <= start <= end <= MAX_SECONDS):
            raise BadRequest("Segments must be in order, within 24 hours.")
        if not isinstance(text, str) or len(text) > MAX_SEGMENT_CHARS:
            raise BadRequest("text must be a string of bounded length.")
        try:
            text.encode("utf-8")
        except UnicodeEncodeError:
            raise BadRequest("text must be valid Unicode.") from None
        if "\x00" in text:
            raise BadRequest("text must not contain NUL.")
        previous = start
        spoken = spoken or bool(text.strip())
        segment = {"start": start, "end": end, "text": text}
        # A bad label is dropped, not refused: the text is worth keeping.
        # Anything else is dropped too.
        speaker = item.get("speaker")
        if type(speaker) is int and 1 <= speaker <= MAX_SPEAKERS:
            segment["speaker"] = speaker
        segments.append(segment)
    if not spoken:
        raise BadRequest("The transcript is empty.")
    return segments


def _conflict():
    return _error(409, "This lease no longer counts.")


@worker_endpoint
def claim(request):
    job = worker_queue.claim(_text(_body(request).get("worker"), 64))
    return JsonResponse(job) if job else HttpResponse(status=204)


@worker_endpoint
def renew(request, job_id):
    if not worker_queue.renew(job_id, _lease_id(_body(request))):
        return _conflict()
    return JsonResponse({"lease_seconds": worker_queue.LEASE_SECONDS})


@worker_endpoint
def transcript(request, job_id):
    data = _body(request)
    outcome = worker_queue.submit(
        job_id,
        _lease_id(data),
        _segments(data.get("segments")),
        _text(data.get("model"), 128),
    )
    return JsonResponse({"status": outcome}) if outcome else _conflict()


@worker_endpoint
def failure(request, job_id):
    data = _body(request)
    outcome = worker_queue.fail(
        job_id,
        _lease_id(data),
        _text(data.get("error"), 1000),
        data.get("release") is True,
    )
    return JsonResponse({"status": outcome}) if outcome else _conflict()
