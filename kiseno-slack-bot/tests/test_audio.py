from __future__ import annotations

import asyncio
import io
from typing import BinaryIO

import httpx
import pytest
from app import audio
from app.audio import FAILED, NO_SPEECH, NOT_ALLOWED, NOT_DOWNLOADED, UNREADABLE, Transcriber
from app.files import Download, Heard, Saved, SlackFileFetcher
from app.litellm_client import TRANSCRIPTION_ROUTE, LiteLLMClient
from conftest import USER_KEY, FakeFetcher, FakeLiteLLM, slack_file

M4A = b"\x00\x00\x00\x20ftypM4A fake audio"


def memo(file_id: str = "F1", **extra) -> dict:
    return slack_file(file_id, "memo.m4a", "audio/mp4", size=len(M4A), **extra)


def fetcher_for(*files: dict, data: bytes = M4A, content_type: str = "audio/mp4") -> FakeFetcher:
    return FakeFetcher({f["url_private_download"]: Download(data, content_type, True) for f in files})


def transcriber(litellm_client: LiteLLMClient, fetcher, **kwargs) -> Transcriber:
    return Transcriber(litellm=litellm_client, model="whisper-large-v3", files=fetcher, **kwargs)


@pytest.mark.asyncio
async def test_a_recording_is_transcribed_once_with_the_writers_key(litellm_client, fake_litellm):
    f = memo()
    started: list[str] = []
    whisper = transcriber(litellm_client, fetcher_for(f))

    first = whisper.reader(USER_KEY, started.append)
    second = whisper.reader("sk-someone-else")
    heard = await first.read(f, "memo.m4a", "audio/mp4")
    again = await second.read(f, "memo.m4a", "audio/mp4")

    assert heard == again == Heard(text="Wir beginnen mit dem Workshop.", truncated=False)
    assert started == ["memo.m4a"]
    assert first.transcribed == ["memo.m4a"] and second.transcribed == []
    [request] = fake_litellm.transcriptions
    assert request.url.path == TRANSCRIPTION_ROUTE
    assert request.headers["authorization"] == f"Bearer {USER_KEY}"
    body = request.content
    assert b'name="model"\r\n\r\nwhisper-large-v3\r\n' in body
    assert b'name="response_format"\r\n\r\njson\r\n' in body
    assert b'filename="memo.m4a"' in body and b"Content-Type: audio/mp4" in body and M4A in body


@pytest.mark.asyncio
async def test_a_recording_over_the_limit_is_not_downloaded(litellm_client, fake_litellm):
    f = slack_file("F1", "talk.wav", "audio/wav", size=150_000_000)
    fetcher = fetcher_for(f)

    result = await transcriber(litellm_client, fetcher).reader(USER_KEY).read(f, "talk.wav", "audio/wav")

    assert result.startswith("too large to transcribe at 150 MB; the limit is 100 MB, so ask for an MP3 or M4A file")
    assert fetcher.urls == [] and fake_litellm.transcriptions == []


@pytest.mark.asyncio
async def test_a_download_that_runs_past_the_limit_is_too_large(litellm_client, fake_litellm, monkeypatch):
    monkeypatch.setattr(audio, "MAX_RECORDING_BYTES", 4)
    f = slack_file("F1", "memo.m4a", "audio/mp4")  # Slack did not say how large it is.

    result = await transcriber(litellm_client, fetcher_for(f)).reader(USER_KEY).read(f, "memo.m4a", "audio/mp4")

    assert result.startswith("too large to transcribe; the limit is 100 MB")
    assert fake_litellm.transcriptions == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("response", "note", "lasting"),
    [
        (httpx.Response(400, json={"error": {"message": "Invalid or unsupported audio file."}}), UNREADABLE, True),
        (httpx.Response(401, json={"error": {"message": "team not allowed to access model"}}), NOT_ALLOWED, False),
        (httpx.Response(403, json={"detail": "Virtual key is not allowed to call this route."}), NOT_ALLOWED, False),
        (
            httpx.Response(429, json={"error": {"message": "Budget has been exceeded!\nmore"}}),
            "LiteLLM refused the transcription: Budget has been exceeded!",
            False,
        ),
        (httpx.Response(400, json={"error": {"message": "Invalid model name passed in model=whisper"}}), FAILED, False),
        (httpx.Response(502, text="bad gateway"), FAILED, False),
    ],
    ids=["unreadable", "no-model-access", "no-route", "budget", "unknown-model", "server-error"],
)
async def test_refusals_become_notes_and_only_lasting_ones_are_kept(
    litellm_client, fake_litellm, response, note, lasting
):
    f = memo()
    whisper = transcriber(litellm_client, fetcher_for(f))
    fake_litellm.transcription_responses = [response]

    assert await whisper.reader(USER_KEY).read(f, "memo.m4a", "audio/mp4") == note
    second = await whisper.reader(USER_KEY).read(f, "memo.m4a", "audio/mp4")

    if lasting:
        assert second == note and len(fake_litellm.transcriptions) == 1
    else:
        assert isinstance(second, Heard) and len(fake_litellm.transcriptions) == 2


@pytest.mark.asyncio
async def test_silence_and_unreachable_files_get_a_note(litellm_client, fake_litellm):
    f = memo()
    fake_litellm.transcript = "   "
    assert await transcriber(litellm_client, fetcher_for(f)).reader(USER_KEY).read(f, "m", "audio/mp4") == NO_SPEECH

    sign_in = fetcher_for(f, data=b"<html>Sign in</html>", content_type="text/html")
    assert await transcriber(litellm_client, sign_in).reader(USER_KEY).read(f, "m", "audio/mp4") == NOT_DOWNLOADED
    no_url = {"id": "F2", "name": "x.mp3", "mimetype": "audio/mpeg"}
    assert await transcriber(litellm_client, sign_in).reader(USER_KEY).read(no_url, "x", "audio/mpeg") == NOT_DOWNLOADED
    assert len(fake_litellm.transcriptions) == 1


@pytest.mark.asyncio
async def test_two_messages_at_once_share_one_transcription(litellm_client, fake_litellm):
    f = memo()
    gate = asyncio.Event()

    class SlowFetcher(FakeFetcher):
        async def save(self, url: str, dest: BinaryIO, *, max_bytes: int) -> Saved:
            await gate.wait()
            return await super().save(url, dest, max_bytes=max_bytes)

    slow = SlowFetcher({f["url_private_download"]: Download(M4A, "audio/mp4", True)})
    whisper = transcriber(litellm_client, slow)
    readers = [whisper.reader(USER_KEY), whisper.reader(USER_KEY)]
    tasks = [asyncio.create_task(r.read(f, "memo.m4a", "audio/mp4")) for r in readers]
    await asyncio.sleep(0)
    gate.set()
    results = await asyncio.gather(*tasks)

    assert results[0] == results[1] and isinstance(results[0], Heard)
    assert len(fake_litellm.transcriptions) == 1
    assert [r.transcribed for r in readers] == [["memo.m4a"], []]
    assert whisper._locks == {}


@pytest.mark.asyncio
async def test_the_cache_keeps_the_newest_transcripts(litellm_client, fake_litellm):
    files = [memo(f"F{i}") for i in range(3)]
    whisper = transcriber(litellm_client, fetcher_for(*files), cache_size=2)

    for f in files:
        await whisper.reader(USER_KEY).read(f, "memo.m4a", "audio/mp4")
    await whisper.reader(USER_KEY).read(files[2], "memo.m4a", "audio/mp4")
    await whisper.reader(USER_KEY).read(files[0], "memo.m4a", "audio/mp4")

    assert len(fake_litellm.transcriptions) == 4


@pytest.mark.asyncio
async def test_a_long_transcript_is_cut(litellm_client, fake_litellm, monkeypatch):
    monkeypatch.setattr(audio, "MAX_TRANSCRIPT_CHARS", 10)
    f = memo()
    fake_litellm.transcript = "x" * 25

    heard = await transcriber(litellm_client, fetcher_for(f)).reader(USER_KEY).read(f, "memo.m4a", "audio/mp4")

    assert heard == Heard(text="x" * 10, truncated=True)


@pytest.mark.asyncio
async def test_the_fetcher_saves_into_a_file_and_stops_at_the_limit():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"a" * 100, headers={"content-type": "audio/mpeg"})

    fetcher = SlackFileFetcher("xoxb-test", httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    whole, cut = io.BytesIO(), io.BytesIO()

    assert await fetcher.save("https://files.slack.com/a.mp3", whole, max_bytes=1000) == Saved("audio/mpeg", True)
    assert await fetcher.save("https://files.slack.com/a.mp3", cut, max_bytes=10) == Saved("audio/mpeg", False)
    assert whole.getvalue() == b"a" * 100 and cut.getvalue() == b"a" * 10


@pytest.mark.asyncio
async def test_the_client_reports_a_response_without_text():
    fake = FakeLiteLLM()
    fake.transcription_responses = [httpx.Response(200, json={"segments": []})]
    client = LiteLLMClient("http://litellm.test", "sk-mint", transport=httpx.MockTransport(fake.handler))

    with pytest.raises(Exception, match="no text"):
        await client.transcribe(USER_KEY, model="whisper-large-v3", file=io.BytesIO(M4A), filename="m", content_type="")
