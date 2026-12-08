"""Slack events -> agent: routing, identity, history, the streamed reply."""

from __future__ import annotations

import contextlib
import logging
from collections import OrderedDict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any, Literal

import httpx

from app.a2a import AnswerFile, StreamState, build_stream_request
from app.agents import AgentSpec, AgentStore
from app.audio import Transcriber
from app.files import Attachments, Fetcher, Image, collect, message_files
from app.identity import Grant, IdentityService, Refusal, SlackWorkspace
from app.litellm_client import LiteLLMClient, LiteLLMError
from app.responder import ThrottledMessage
from app.slack_format import (
    SLACK_TEXT_LIMIT,
    history_line,
    markdown_to_mrkdwn,
    slack_to_plain,
    split_message,
    user_ids_in,
)

logger = logging.getLogger(__name__)

EventKind = Literal["mention", "message"]

DM_HISTORY_LIMIT = 20
THREAD_HISTORY_LIMIT = 50
THREAD_PAGES = 5
MAX_PROMPT_CHARS = 24_000
SEEN_EVENTS = 2_000
# Plain messages and the subtypes that are still a person writing something new.
ACCEPTED_SUBTYPES = frozenset({None, "file_share", "thread_broadcast"})
WORKING_REACTION = "eyes"
PLACEHOLDER = ":hourglass_flowing_sand: _Thinking…_"
# Files the agent may attach to its answer; the runner makes only these, the bot checks again.
UPLOAD_TYPES = frozenset({"text/csv", "text/markdown", "text/plain"})
MAX_UPLOADS = 5
MAX_UPLOAD_BYTES = 1_000_000
GENERIC_ERROR = ":warning: Something went wrong on my side. Please try again in a moment."
# Recording someone's private spoken words without consent is an offence (section 201 StGB).
CONSENT_NOTE = "_I transcribed {names} with Whisper. Please share recordings only when everyone in them agreed._"


def route(store: AgentStore, *, kind: EventKind, channel: str, channel_type: str | None) -> AgentSpec | None:
    """Which agent answers an event, or None to stay quiet.

    - Mentions go to the agent that lists the channel, else to the default agent.
    - DMs go to the default agent if it has ``slack.dm: true``.
    - Other channel messages go to the channel's agent only if it has ``slack.listen: all``.

    ``SlackBot`` also answers replies in threads it has answered in, as if they were mentions.
    """
    if kind == "mention":
        return store.agent_for_channel(channel) or store.default_agent()
    if channel_type == "im":
        agent = store.default_agent()
        return agent if agent is not None and agent.slack.dm else None
    if channel_type in ("channel", "group"):
        agent = store.agent_for_channel(channel)
        return agent if agent is not None and agent.slack.listen == "all" else None
    return None


def is_ignored(event: Mapping[str, Any], *, kind: EventKind, bot_user_id: str | None) -> bool:
    """Bot messages, edits, joins and other housekeeping events get no answer."""
    if event.get("subtype") not in ACCEPTED_SUBTYPES:
        return True
    if event.get("bot_id") or event.get("bot_profile") or event.get("edited"):
        return True
    user = event.get("user")
    if not user or user == bot_user_id:
        return True
    if (
        kind == "message"
        and event.get("channel_type") != "im"
        and bot_user_id
        and f"<@{bot_user_id}>" in (event.get("text") or "")
    ):
        # The app_mention event for the same post handles it.
        return True
    return False


def render_progress(state: StreamState) -> str:
    answer = state.answer
    status = state.status or "Thinking…"
    if not answer:
        return f":hourglass_flowing_sand: _{status}_"
    text = markdown_to_mrkdwn(answer)
    if len(text) > SLACK_TEXT_LIMIT:
        text = text[: SLACK_TEXT_LIMIT - 1] + "…"
    return f"{text}\n\n:hourglass_flowing_sand: _{status}_"


def short(text: str, limit: int = 300) -> str:
    first_line = text.strip().splitlines()[0] if text.strip() else ""
    return first_line if len(first_line) <= limit else first_line[: limit - 1] + "…"


def render_final(state: StreamState) -> str:
    if state.error:
        return f":warning: The agent stopped with an error: {short(state.error)}"
    answer = state.answer
    if answer:
        return markdown_to_mrkdwn(answer)
    if state.state in ("completed", None) and state.done:
        return "_The agent finished without an answer._"
    return ":warning: The agent stopped before it finished. Please try again."


def error_text(exc: Exception) -> str:
    if isinstance(exc, Refusal):
        return str(exc)
    if isinstance(exc, LiteLLMError):
        if exc.status_code == 429 or "budget" in exc.detail.lower():
            return f":warning: LiteLLM refused the request: {short(exc.detail)}"
        if exc.status_code in (401, 403):
            return ":warning: LiteLLM did not let me run this agent for you. Please ask a LiteLLM admin."
        if exc.status_code == 404:
            return ":warning: The agent isn't available in LiteLLM right now. Please try again later."
        return ":warning: The LLM gateway returned an error. Please try again in a moment."
    if isinstance(exc, httpx.TimeoutException):
        return ":warning: The agent took too long to answer. Please try again."
    if isinstance(exc, httpx.TransportError):
        return ":warning: I couldn't reach the LLM gateway. Please try again in a moment."
    return GENERIC_ERROR


@dataclass(frozen=True)
class Reply:
    channel: str
    channel_type: str | None
    user: str
    ts: str
    thread_ts: str | None
    """Where the answer goes: the thread, or None for a top-level DM."""


@dataclass(frozen=True)
class Prompt:
    text: str
    images: list[Image]
    transcribed: tuple[str, ...] = ()
    """Recordings this request transcribed; those from the cache are not listed."""


def transcribing(name: str) -> str:
    return f":hourglass_flowing_sand: _Transcribing {name}…_"


class SlackBot:
    def __init__(
        self,
        *,
        client: Any,
        store: AgentStore,
        identity: IdentityService,
        litellm: LiteLLMClient,
        workspace: SlackWorkspace,
        bot_user_id: str | None,
        bot_name: str = "Qwen-Bot",
        update_interval: float = 1.5,
        files: Fetcher | None = None,
        transcriber: Transcriber | None = None,
    ):
        self.client = client
        self.files = files
        self.transcriber = transcriber
        self.store = store
        self.identity = identity
        self.litellm = litellm
        self.workspace = workspace
        self.bot_user_id = bot_user_id
        self.bot_name = bot_name
        self.update_interval = update_interval
        self._seen: OrderedDict[tuple[str, str], None] = OrderedDict()

    # Entry points for the Bolt listeners

    async def on_app_mention(self, event: Mapping[str, Any], body: Mapping[str, Any] | None = None) -> None:
        await self._dispatch(event, kind="mention", body=body)

    async def on_message(self, event: Mapping[str, Any], body: Mapping[str, Any] | None = None) -> None:
        await self._dispatch(event, kind="message", body=body)

    async def _dispatch(self, event: Mapping[str, Any], *, kind: EventKind, body: Mapping[str, Any] | None) -> None:
        if body is not None and not self._from_our_org(body):
            return
        if is_ignored(event, kind=kind, bot_user_id=self.bot_user_id):
            return
        channel = event.get("channel")
        ts = event.get("ts")
        if not channel or not ts or self._already_seen(channel, ts):
            return
        channel_type = event.get("channel_type") or ("im" if str(channel).startswith("D") else None)
        agent = route(self.store, kind=kind, channel=channel, channel_type=channel_type)
        if agent is None and await self._follows_up(event, kind=kind, channel_type=channel_type):
            agent = route(self.store, kind="mention", channel=channel, channel_type=channel_type)
        if agent is None:
            if channel_type == "im":
                await self._post(channel, None, "Sorry, I don't take direct messages at the moment.")
            elif kind == "mention":
                await self._post(channel, event.get("thread_ts") or ts, "Sorry, no agent is set up to answer here yet.")
            return
        thread_ts = event.get("thread_ts") or (None if channel_type == "im" else ts)
        reply = Reply(channel=channel, channel_type=channel_type, user=event["user"], ts=ts, thread_ts=thread_ts)
        try:
            await self.handle(event, agent, reply)
        except Exception:
            logger.exception("Unhandled error for a message in %s", channel)

    def _from_our_org(self, body: Mapping[str, Any]) -> bool:
        """The envelope names the installation's organization or workspace; drop anything else.

        This is not proof of who wrote the message: Slack Connect users arrive in the same
        envelope, so the writer is checked separately with ``users.info``.
        """
        if self.workspace.enterprise_id and body.get("enterprise_id"):
            return body["enterprise_id"] == self.workspace.enterprise_id
        return body.get("team_id") in (None, self.workspace.team_id)

    async def _follows_up(self, event: Mapping[str, Any], *, kind: EventKind, channel_type: str | None) -> bool:
        """A channel thread reply without a mention, in a thread the bot has answered in.

        Such a reply is treated like a mention, so a conversation that started with a mention
        goes on without one. A reply that mentions someone else is meant for that person.
        """
        thread_ts = event.get("thread_ts")
        if kind != "message" or channel_type not in ("channel", "group") or self.bot_user_id is None:
            return False
        if not thread_ts or thread_ts == event.get("ts") or user_ids_in(event.get("text") or ""):
            return False
        try:
            messages = await self._thread_messages(event["channel"], thread_ts)
        except Exception:
            logger.exception("Could not read thread %s in %s", thread_ts, event["channel"])
            return False
        return any(m.get("user") == self.bot_user_id for m in messages)

    def _already_seen(self, channel: str, ts: str) -> bool:
        key = (channel, ts)
        if key in self._seen:
            return True
        self._seen[key] = None
        while len(self._seen) > SEEN_EVENTS:
            self._seen.popitem(last=False)
        return False

    # The answer

    async def handle(self, event: Mapping[str, Any], agent: AgentSpec, reply: Reply) -> None:
        try:
            grant = await self.identity.authorize(reply.user, agent)
        except Refusal as refusal:
            logger.info("Refused Slack user %s for agent %s: %s", reply.user, agent.name, refusal.reason)
            await self._refuse(reply, str(refusal))
            return
        except Exception:
            logger.exception("Identity check failed for Slack user %s", reply.user)
            await self._refuse(reply, GENERIC_ERROR)
            return

        await self._react("reactions_add", reply)
        placeholder = await self._post(reply.channel, reply.thread_ts, PLACEHOLDER)
        if placeholder is None:
            return
        message = ThrottledMessage(
            self.client,
            channel=reply.channel,
            ts=placeholder,
            thread_ts=reply.thread_ts,
            min_interval=self.update_interval,
        )
        files: list[AnswerFile] = []
        prompt: Prompt | None = None
        try:
            prompt = await self.build_prompt(
                event, reply, exclude={placeholder}, key=grant.key, status=lambda name: message.set(transcribing(name))
            )
            final, files = await self._run_agent(agent, grant, prompt, reply, message)
        except Exception as exc:
            if isinstance(exc, (LiteLLMError, httpx.HTTPError, Refusal)):
                logger.warning("Agent call for %s failed: %s", agent.name, exc)
            else:
                logger.exception("Agent call for %s failed", agent.name)
            final = error_text(exc)
        if prompt is not None and prompt.transcribed:
            final = f"{final}\n\n{CONSENT_NOTE.format(names=', '.join(prompt.transcribed))}"
        await message.finish(final)
        await self._upload(reply, files)
        await self._react("reactions_remove", reply)

    async def _run_agent(
        self,
        agent: AgentSpec,
        grant: Grant,
        prompt: Prompt,
        reply: Reply,
        message: ThrottledMessage,
    ) -> tuple[str, list[AnswerFile]]:
        """The final text, and the files the agent attached unless it failed."""
        request = build_stream_request(
            prompt.text,
            images=prompt.images,
            slack={
                "team": self.workspace.team_id,
                "channel": reply.channel,
                "thread_ts": reply.thread_ts or reply.ts,
                "user": reply.user,
            },
        )
        for attempt in (1, 2):
            state = StreamState()
            try:
                stream = self.litellm.stream_agent(grant.agent_id, grant.key, request)
                async with contextlib.aclosing(stream):
                    async for envelope in stream:
                        state.apply(envelope)
                        if state.done:
                            break
                        message.set(render_progress(state))
            except LiteLLMError as exc:
                # A cached key that LiteLLM no longer accepts: mint a fresh one once.
                if exc.status_code == 401 and attempt == 1 and state.events == 0:
                    self.identity.forget_key(grant.litellm_user_id)
                    grant = await self.identity.authorize(reply.user, agent)
                    continue
                raise
            return render_final(state), [] if state.error else state.files
        raise AssertionError("unreachable")

    async def build_prompt(
        self,
        event: Mapping[str, Any],
        reply: Reply,
        *,
        exclude: set[str],
        key: str | None = None,
        status: Callable[[str], None] | None = None,
    ) -> Prompt:
        """The conversation as ``<display name>: <text>`` lines, the current request last.

        Text files and transcripts of the conversation come before it; images go along as separate parts.
        Recordings are transcribed with the writer's ``key``; ``status`` gets each recording's name first.
        """
        if reply.thread_ts is not None:
            messages = await self._thread_messages(reply.channel, reply.thread_ts)
        else:
            messages = await self._dm_messages(reply.channel)
        current_ts = float(reply.ts)
        earlier = [
            m
            for m in messages
            if m.get("ts") not in exclude
            and m.get("ts") != reply.ts
            and float(m.get("ts") or 0) < current_ts
            and m.get("subtype") in ACCEPTED_SUBTYPES | {"bot_message"}
            and ((m.get("text") or "").strip() or message_files(m))
        ]
        current = dict(event)
        if not message_files(current):
            # Slack does not put the files on every event type; the fetched copy of the message has them.
            stored = next((m for m in messages if m.get("ts") == reply.ts), None)
            if stored is not None and message_files(stored):
                current["files"] = stored["files"]
        names = await self._names(earlier + [current])
        newest_first = [(m, self._speaker(m, names)) for m in reversed([*earlier, current])]
        audio = self.transcriber.reader(key, status) if self.transcriber is not None and key else None
        attachments = await collect(newest_first, self.files, audio)
        lines = [self._line(m, names, attachments) for m in earlier]
        last = self._line(current, names, attachments)
        while lines and sum(len(line) + 1 for line in lines) + len(last) > MAX_PROMPT_CHARS:
            lines.pop(0)
        conversation = "\n".join([*lines, last])
        files = attachments.text_block()
        return Prompt(
            text=f"{files}\n\n{conversation}" if files else conversation,
            images=attachments.images,
            transcribed=tuple(audio.transcribed) if audio is not None else (),
        )

    def _line(self, message: Mapping[str, Any], names: dict[str, str], attachments: Attachments) -> str:
        text = slack_to_plain(message.get("text") or "", names)
        return history_line(self._speaker(message, names), " ".join([text, *attachments.notes_for(message)]).strip())

    async def _thread_messages(self, channel: str, thread_ts: str) -> list[dict[str, Any]]:
        messages: list[dict[str, Any]] = []
        cursor = None
        for _ in range(THREAD_PAGES):
            kwargs: dict[str, Any] = {"channel": channel, "ts": thread_ts, "limit": 200}
            if cursor:
                kwargs["cursor"] = cursor
            response = await self.client.conversations_replies(**kwargs)
            messages.extend(response.get("messages") or [])
            cursor = (response.get("response_metadata") or {}).get("next_cursor")
            if not response.get("has_more") or not cursor:
                break
        return messages[-THREAD_HISTORY_LIMIT:]

    async def _dm_messages(self, channel: str) -> list[dict[str, Any]]:
        response = await self.client.conversations_history(channel=channel, limit=DM_HISTORY_LIMIT)
        return list(reversed(response.get("messages") or []))

    async def _names(self, messages: list[Mapping[str, Any]]) -> dict[str, str]:
        ids: set[str] = set()
        for m in messages:
            if m.get("user") and not m.get("bot_id"):
                ids.add(m["user"])
            ids |= user_ids_in(m.get("text") or "")
        names = {}
        for user_id in sorted(ids):
            names[user_id] = self.bot_name if user_id == self.bot_user_id else await self.identity.display_name(user_id)
        return names

    def _speaker(self, message: Mapping[str, Any], names: dict[str, str]) -> str:
        if message.get("user") == self.bot_user_id:
            return self.bot_name
        if message.get("bot_id"):
            profile = message.get("bot_profile") or {}
            return profile.get("name") or message.get("username") or "bot"
        user = message.get("user") or "unknown"
        return names.get(user, user)

    # Slack calls (best effort: a failed reaction must not stop the answer)

    async def _post(self, channel: str, thread_ts: str | None, text: str) -> str | None:
        try:
            response = await self.client.chat_postMessage(
                channel=channel, thread_ts=thread_ts, text=split_message(text)[0]
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("chat.postMessage failed in %s: %s", channel, exc)
            return None
        return response.get("ts")

    async def _upload(self, reply: Reply, files: Sequence[AnswerFile]) -> None:
        """Upload the agent's files into the answer's thread; one short note names any that could not go up."""
        failed: list[str] = []
        for index, file in enumerate(files):
            name = PurePosixPath(file.name.replace("\\", "/")).name or "file"
            media_type = file.media_type.split(";")[0].strip().lower()
            if index >= MAX_UPLOADS or media_type not in UPLOAD_TYPES or len(file.data) > MAX_UPLOAD_BYTES:
                logger.warning("Not uploading a %s file of %d bytes in %s", media_type, len(file.data), reply.channel)
                failed.append(name)
                continue
            try:
                await self.client.files_upload_v2(
                    channel=reply.channel, thread_ts=reply.thread_ts, file=file.data, filename=name, title=name
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("files.uploadV2 failed in %s: %s", reply.channel, exc)
                failed.append(name)
        if failed:
            await self._post(reply.channel, reply.thread_ts, f":warning: I couldn't attach {', '.join(failed)}.")

    async def _refuse(self, reply: Reply, text: str) -> None:
        if reply.channel_type == "im":
            await self._post(reply.channel, reply.thread_ts, text)
            return
        try:
            await self.client.chat_postEphemeral(
                channel=reply.channel, user=reply.user, thread_ts=reply.thread_ts, text=text
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("chat.postEphemeral failed in %s: %s", reply.channel, exc)

    async def _react(self, method: str, reply: Reply) -> None:
        try:
            await getattr(self.client, method)(channel=reply.channel, timestamp=reply.ts, name=WORKING_REACTION)
        except Exception as exc:  # noqa: BLE001
            logger.debug("%s failed: %s", method, exc)
