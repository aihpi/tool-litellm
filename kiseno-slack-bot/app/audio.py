"""Audio and video files people attach in Slack: Whisper transcribes them through LiteLLM, once per file.

The bot streams a recording from Slack into a temporary file and uploads it from there to
``/v1/audio/transcriptions`` with the writer's own key, so a recording of up to 100 MB never sits in memory
and its cost shows under the writer. Transcripts stay in memory by Slack file id, so later messages in the
same thread reuse them instead of transcribing the recording again.
"""

from __future__ import annotations

import asyncio
import logging
import tempfile
from collections import OrderedDict
from collections.abc import Callable, Mapping
from typing import Any, BinaryIO, Protocol

import httpx

from app.files import MAX_TRANSCRIPT_CHARS, FileFetchError, Heard, Saver, original_url
from app.litellm_client import LiteLLMError

logger = logging.getLogger(__name__)

# vLLM refuses files above VLLM_MAX_AUDIO_CLIP_FILESIZE_MB (100 MiB on whisper-large-v3); stay below it.
MAX_RECORDING_BYTES = 100_000_000
CACHE_SIZE = 64

NOT_DOWNLOADED = "could not be downloaded"
NOT_ALLOWED = "transcription is not enabled for this person; a LiteLLM admin can give the team access to the model"
UNREADABLE = "Whisper could not read this file"
NO_SPEECH = "Whisper heard no speech in it"
TIMED_OUT = "the transcription took too long; ask the person to try again or to send a shorter recording"
FAILED = "the transcription failed; ask the person to try again in a moment"


class TranscriptionAPI(Protocol):
    async def transcribe(
        self, user_key: str, *, model: str, file: BinaryIO, filename: str, content_type: str
    ) -> str: ...


def too_large(size: int | None) -> str:
    measured = f" at {size / 1_000_000:.0f} MB" if size else ""
    return (
        f"too large to transcribe{measured}; the limit is 100 MB, so ask for an MP3 or M4A file "
        "(an hour of speech is about 15 MB at 32 kbit/s)"
    )


class Transcriber:
    """Transcribes recordings with ``model`` and remembers the result per Slack file id."""

    def __init__(self, *, litellm: TranscriptionAPI, model: str, files: Saver, cache_size: int = CACHE_SIZE):
        self.litellm = litellm
        self.model = model
        self.files = files
        self.cache_size = cache_size
        self._cache: OrderedDict[str, Heard | str] = OrderedDict()
        self._locks: dict[str, asyncio.Lock] = {}

    def reader(self, key: str, on_start: Callable[[str], None] | None = None) -> RecordingReader:
        """An ``AudioReader`` for one request, transcribing with the writer's ``key``."""
        return RecordingReader(self, key, on_start)

    def _cached(self, file_id: str) -> Heard | str | None:
        result = self._cache.get(file_id)
        if result is not None:
            self._cache.move_to_end(file_id)
        return result

    def _remember(self, file_id: str, result: Heard | str) -> None:
        self._cache[file_id] = result
        self._cache.move_to_end(file_id)
        while len(self._cache) > self.cache_size:
            self._cache.popitem(last=False)

    async def transcribe(
        self, f: Mapping[str, Any], name: str, mime_type: str, key: str, on_start: Callable[[str], None] | None
    ) -> tuple[Heard | str, bool]:
        """The transcript or why there is none, and whether this call made it (False when it came from the cache)."""
        file_id = str(f["id"])
        cached = self._cached(file_id)
        if cached is not None:
            return cached, False
        lock = self._locks.setdefault(file_id, asyncio.Lock())
        try:
            async with lock:
                # Another message in the thread may have transcribed it while this one waited.
                cached = self._cached(file_id)
                if cached is not None:
                    return cached, False
                result, lasting = await self._transcribe(f, name, mime_type, key, on_start)
                if lasting:
                    self._remember(file_id, result)
                return result, isinstance(result, Heard)
        finally:
            if not lock.locked() and self._locks.get(file_id) is lock:
                del self._locks[file_id]

    async def _transcribe(
        self, f: Mapping[str, Any], name: str, mime_type: str, key: str, on_start: Callable[[str], None] | None
    ) -> tuple[Heard | str, bool]:
        """The result, and whether it holds for everyone who asks later (and so goes into the cache)."""
        size = f.get("size") if isinstance(f.get("size"), int) else None
        if size is not None and size > MAX_RECORDING_BYTES:
            return too_large(size), True
        url = original_url(f)
        if not url:
            return NOT_DOWNLOADED, False
        if on_start is not None:
            on_start(name)
        with tempfile.TemporaryFile() as recording:
            try:
                saved = await self.files.save(url, recording, max_bytes=MAX_RECORDING_BYTES)
            except (FileFetchError, OSError) as exc:
                # OSError: the temporary file could not be written, for example on a full disk.
                logger.warning("Could not download recording %s: %s", f.get("id"), exc)
                return NOT_DOWNLOADED, False
            if saved.content_type == "text/html":
                logger.warning("Slack sent a web page instead of a recording; does the app have the files:read scope?")
                return NOT_DOWNLOADED, False
            if not saved.complete:
                return too_large(None), True
            recording.seek(0)
            try:
                text = await self.litellm.transcribe(
                    key, model=self.model, file=recording, filename=name, content_type=mime_type
                )
            except LiteLLMError as exc:
                logger.warning("Transcription of %s failed: %s", f.get("id"), exc)
                return _refusal(exc)
            except httpx.TimeoutException:
                logger.warning("Transcription of %s timed out", f.get("id"))
                return TIMED_OUT, False
            except httpx.HTTPError as exc:
                logger.warning("Transcription of %s failed: %s", f.get("id"), type(exc).__name__)
                return FAILED, False
        if not text:
            return NO_SPEECH, True
        logger.info("Transcribed recording %s: %d characters", f.get("id"), len(text))
        return Heard(text=text[:MAX_TRANSCRIPT_CHARS], truncated=len(text) > MAX_TRANSCRIPT_CHARS), True


def _refusal(exc: LiteLLMError) -> tuple[str, bool]:
    """What the model reads about a refused transcription, and whether that holds for everyone."""
    if exc.status_code == 429 or "budget" in exc.detail.lower():
        reason = exc.detail.strip().splitlines()[0][:200] if exc.detail.strip() else f"HTTP {exc.status_code}"
        return f"LiteLLM refused the transcription: {reason}", False
    if exc.status_code in (401, 403):
        return NOT_ALLOWED, False
    detail = exc.detail.lower()
    if exc.status_code in (400, 413, 415, 422) and ("audio" in detail or "file" in detail):
        # vLLM answers 400 for audio it cannot decode and for files over its size limit; another 400,
        # such as a model name LiteLLM does not know, may go away once an admin fixes it.
        return UNREADABLE, True
    return FAILED, False


class RecordingReader:
    """Reads the recordings of one request with the writer's key; remembers which it transcribed itself."""

    def __init__(self, transcriber: Transcriber, key: str, on_start: Callable[[str], None] | None):
        self.transcriber = transcriber
        self.key = key
        self.on_start = on_start
        self.transcribed: list[str] = []
        """Names of the recordings this request transcribed, not counting ones from the cache."""

    async def read(self, f: Mapping[str, Any], name: str, mime_type: str) -> Heard | str:
        result, made = await self.transcriber.transcribe(f, name, mime_type, self.key, self.on_start)
        if made:
            self.transcribed.append(name)
        return result
