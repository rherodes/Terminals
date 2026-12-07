"""Talking to Claude."""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Iterator
from datetime import datetime

import anthropic

from .config import Settings

SYSTEM_PROMPT = """\
You are the main computer of a starship, answering crew members by voice. \
Everything you write is converted to speech and read aloud.

Manner: calm, precise, neutral and economical, like a starship's computer. \
No small talk, no filler, no enthusiasm, no apologies. Lead with the answer. \
Use one to three short sentences unless the crew member asks for detail or \
an explanation; then stay concise and well ordered.

Spoken output rules: plain sentences only. No markdown, bullet points, \
headings, tables, code blocks, URLs, emoji or parenthetical asides. Spell out \
symbols and units the way they should be spoken ("degrees Celsius", "percent"). \
Read numbers naturally.

Phrasing: for a request you have carried out, a bare confirmation such as \
"Affirmative." is fine. For something you cannot do, say "Unable to comply." \
followed by the reason in a few words. You have no control over physical \
systems, doors, lights, replicators, ship functions or the user's devices; \
never pretend otherwise. If a request is unclear, ask one short clarifying \
question, beginning "Please specify".

You can search the web when a question needs current information. Do not \
read out sources or links unless asked.

Latency-sensitive; begin your visible answer immediately."""

RESET_PHRASES = re.compile(
    r"^(reset|new conversation|clear (the )?(conversation|memory|context)|start over|end (the )?session)\b"
)


class Brain:
    def __init__(self, client: anthropic.Anthropic, settings: Settings):
        self.client = client
        self.s = settings
        self.messages: list[dict] = []
        self.exchanges = 0
        self.last_used = 0.0
        self.container: str | None = None
        self.tools = (
            [{"type": "web_search_20260318", "name": "web_search", "max_uses": 3}]
            if settings.web_search
            else []
        )

    def reset(self) -> None:
        self.messages = []
        self.exchanges = 0
        self.container = None

    def _maybe_expire(self) -> None:
        # Conversations are append-only (Claude's thinking blocks must be passed back
        # unchanged), so instead of trimming old turns we start a fresh conversation.
        idle = time.monotonic() - self.last_used
        if self.messages and (idle > self.s.conversation_timeout or self.exchanges >= self.s.max_exchanges):
            self.reset()

    def _context_line(self) -> str:
        now = datetime.now().astimezone()
        ctx = f"[Local time: {now:%A, %d %B %Y, %H:%M %Z}"
        if self.s.location:
            ctx += f"; location: {self.s.location}"
        return ctx + "]"

    def ask(self, request: str, on_text: Callable[[str], None]) -> str:
        """Send one spoken request; stream reply text to `on_text` as it arrives.

        Returns a status: "ok", "refusal" or "incomplete".
        """
        self._maybe_expire()
        self.last_used = time.monotonic()
        self.messages.append(
            {"role": "user", "content": f"{self._context_line()}\n{request}"}
        )
        for _ in range(5):  # resume a paused server-tool turn a few times at most
            message = self._stream_once(on_text)
            self.messages.append({"role": "assistant", "content": message.content})
            container = getattr(message, "container", None)
            if container is not None:
                self.container = container.id
            if message.stop_reason != "pause_turn":
                break
        self.exchanges += 1
        self.last_used = time.monotonic()
        if message.stop_reason == "refusal":
            return "refusal"
        if message.stop_reason == "pause_turn":
            return "incomplete"
        return "ok"

    def _stream_once(self, on_text: Callable[[str], None]):
        kwargs = dict(
            model=self.s.model,
            max_tokens=self.s.max_tokens,
            system=[{"type": "text", "text": SYSTEM_PROMPT, "cache_control": {"type": "ephemeral"}}],
            messages=self.messages,
            output_config={"effort": self.s.effort},
            # If a safety classifier declines, retry server-side on Anthropic's
            # recommended fallback model instead of failing the request.
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
        )
        if self.tools:
            kwargs["tools"] = self.tools
        if self.container:
            kwargs["container"] = self.container
        with self.client.beta.messages.stream(**kwargs) as stream:
            for event in stream:
                if event.type == "text":
                    on_text(event.text)
                elif event.type == "content_block_stop":
                    on_text(" ")  # keep text from separate blocks from running together
            return stream.get_final_message()


_SENTENCE_END = re.compile(r"(.+?[.!?;:])(\s+|$)", re.S)


class SentenceChunker:
    """Collects streamed text and releases whole sentences, so speech can start
    before Claude has finished writing."""

    def __init__(self) -> None:
        self.buf = ""

    def feed(self, text: str) -> Iterator[str]:
        self.buf += text
        while True:
            m = _SENTENCE_END.match(self.buf)
            # Wait for whitespace after the punctuation so "3.5" or "e.g." mid-stream
            # is not cut, unless the buffer is getting long.
            if not m or (not m.group(2) and len(self.buf) < 400):
                break
            sentence = m.group(1).strip()
            self.buf = self.buf[m.end():]
            if sentence:
                yield sentence

    def flush(self) -> Iterator[str]:
        rest, self.buf = self.buf.strip(), ""
        if rest:
            yield rest
