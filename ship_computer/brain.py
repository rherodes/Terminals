"""Talking to Claude.

`Brain` keeps the conversation, adds the time and recalled memories to each
request, streams Claude's reply out as it is written, runs memory tool calls,
and stores each exchange in the memory bank. `SentenceChunker` cuts the
streamed text into sentences so the voice can start speaking early.
"""

from __future__ import annotations

import re
import threading
import time
from collections.abc import Callable, Iterator
from datetime import datetime

import anthropic

from .config import Settings
from .devices import DeviceHub
from .images import ImageTool
from .memory import MEMORY_PROMPT, MEMORY_TOOLS, MemoryBank, run_memory_tool
from .persona import get_persona

# Spoken requests that clear the conversation instead of going to Claude.
RESET_PHRASES = re.compile(
    r"^(reset|new conversation|clear (the )?(conversation|memory|context)|start over|end (the )?session)\b"
)


class Brain:
    """One conversation with Claude, plus the memory bank behind it."""

    def __init__(self, client: anthropic.Anthropic, settings: Settings, memory: MemoryBank | None = None,
                 devices: DeviceHub | None = None, images: ImageTool | None = None):
        self.client = client
        self.s = settings
        self.memory = memory
        self.devices = devices if devices else None  # None when no devices are configured
        self.images = images  # None when there is no status display to show pictures on
        self.system_prompt = get_persona(settings.persona).prompt_for(settings.user_name)
        if memory is not None:
            self.system_prompt += "\n\n" + MEMORY_PROMPT
        if self.devices is not None:
            self.system_prompt += "\n\n" + self.devices.prompt()
        if self.images is not None:
            self.system_prompt += "\n\n" + self.images.prompt()
        self.messages: list[dict] = []  # the conversation so far (working memory)
        self.exchanges = 0  # requests answered in this conversation
        self.last_used = 0.0  # time.monotonic() of the last request
        self.container: str | None = None  # server-tool container id, reused on resume
        self._sleep_thread: threading.Thread | None = None
        # Hook for the status display: on_event(kind, **details).
        self.on_event: Callable[..., None] = lambda kind, **details: None
        self.sleeping = False
        # Fixed order, so the prompt cache stays valid.
        self.tools: list[dict] = list(MEMORY_TOOLS) if memory is not None else []
        if self.devices is not None:
            self.tools.extend(self.devices.tools())  # control_device and/or show_camera
        if self.images is not None:
            self.tools.append(self.images.tool())
        if settings.web_search:
            self.tools.append({"type": "web_search_20260318", "name": "web_search", "max_uses": 3})

    def reset(self) -> None:
        """End the conversation. Its episodes are consolidated in the background."""
        had_conversation = bool(self.messages)
        if had_conversation:
            self.on_event("reset")
        self.messages = []
        self.exchanges = 0
        self.container = None
        if had_conversation:
            self.sleep(background=True)

    def sleep(self, background: bool = False) -> dict | None:
        """Consolidate new episodes into long-term memory."""
        if self.memory is None:
            return None
        if self._sleep_thread and self._sleep_thread.is_alive():
            if background:
                return None
            self._sleep_thread.join()
        if not self.memory.unconsolidated():
            return None

        def work() -> dict | None:
            self.sleeping = True
            self.on_event("sleep_start")
            try:
                result = self.memory.consolidate(self.client, self.s.model, self.s.effort)
                self.on_event("sleep_done", **result)
                return result
            except anthropic.APIError as e:
                print(f"[memory] Consolidation postponed: {e}")
                self.on_event("sleep_failed", error=str(e))
                return None
            finally:
                self.sleeping = False

        if background:
            self._sleep_thread = threading.Thread(target=work, name="sleep", daemon=True)
            self._sleep_thread.start()
            return None
        return work()

    def _maybe_expire(self) -> None:
        # Conversations are append-only (Claude's thinking blocks must be passed back
        # unchanged), so instead of trimming old turns we start a fresh conversation.
        idle = time.monotonic() - self.last_used
        if self.messages and (idle > self.s.conversation_timeout or self.exchanges >= self.s.max_exchanges):
            self.reset()

    def _context_line(self) -> str:
        """The local time (and location, if set), so Claude can answer "what time is it"."""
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
        # Build the user turn: context line, recalled memories, then the request.
        content = self._context_line() + "\n"
        if self.memory is not None:
            recollection = self.memory.recall(request)
            self.on_event("recall", memories=len(recollection.memories), episodes=len(recollection.episodes))
            if recollection:
                content += f"<memory>\n{recollection.render(self.memory.clock())}\n</memory>\n"
        self.messages.append({"role": "user", "content": content + request})

        spoken: list[str] = []  # everything said aloud, for the episode record

        def emit(text: str) -> None:
            spoken.append(text)
            on_text(text)

        status = "incomplete"
        for _ in range(8):  # tool calls and paused server-tool turns, capped
            message = self._stream_once(emit)
            self.messages.append({"role": "assistant", "content": message.content})
            # Web search runs in a server container; pass its id back when resuming.
            container = getattr(message, "container", None)
            if container is not None:
                self.container = container.id
            if message.stop_reason == "refusal":
                status = "refusal"
                break
            if message.stop_reason == "pause_turn":
                # A long server-tool turn paused; sending the conversation back resumes it.
                continue
            searches = sum(1 for b in message.content if b.type == "server_tool_use")
            if searches:
                self.on_event("search", count=searches)
            tool_uses = [b for b in message.content if b.type == "tool_use"]
            if message.stop_reason == "tool_use" and tool_uses:
                self.messages.append({"role": "user", "content": [self._run_tool(b) for b in tool_uses]})
                continue
            # end_turn, or max_tokens (never run a possibly truncated tool call)
            status = "ok"
            break

        self.exchanges += 1
        self.last_used = time.monotonic()
        # Only completed answers become episodes; consolidation learns from them later.
        if self.memory is not None and status == "ok":
            self.memory.encode_episode(request, " ".join("".join(spoken).split()))
            self.on_event("encoded")
        return status

    def _run_tool(self, block) -> dict:
        """Run one client tool call and return its tool_result block."""
        if block.name == "control_device" and self.devices is not None:
            text, is_error = self.devices.run_tool(block.input)
            self.on_event("device", input=block.input, result=text, error=is_error)
        elif block.name == "show_camera" and self.devices is not None:
            text, is_error, media = self.devices.run_camera_tool(block.input)
            if not is_error:  # media is None for "off"
                self.on_event("media", media=media)
        elif block.name == "show_image" and self.images is not None:
            text, is_error, media = self.images.run(block.input)
            if is_error:
                self.on_event("image_failed", result=text)
            else:  # media is None for "clear"
                self.on_event("media", media=media)
        elif self.memory is None:
            text, is_error = f"Unknown tool {block.name}", True
        else:
            text, is_error = run_memory_tool(self.memory, block.name, block.input)
            self.on_event("tool", name=block.name, result=text, error=is_error)
        result = {"type": "tool_result", "tool_use_id": block.id, "content": text}
        if is_error:
            result["is_error"] = True
        return result

    def _stream_once(self, on_text: Callable[[str], None]):
        """Make one streaming API call, passing text to `on_text` as it arrives.
        Returns the complete message."""
        kwargs = dict(
            model=self.s.model,
            max_tokens=self.s.max_tokens,
            # The system prompt never changes, so cache it to cut cost and latency.
            system=[{"type": "text", "text": self.system_prompt, "cache_control": {"type": "ephemeral"}}],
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
        for attempt in range(2):
            try:
                with self.client.beta.messages.stream(**kwargs) as stream:
                    for event in stream:
                        if event.type == "text":
                            on_text(event.text)
                        elif event.type == "content_block_stop":
                            on_text(" ")  # keep text from separate blocks from running together
                    return stream.get_final_message()
            except ValueError:
                # A streamed tool input that could not be parsed as JSON; ask again once.
                if attempt:
                    raise


# Shortest text ending in sentence punctuation, plus the whitespace after it (if any yet).
_SENTENCE_END = re.compile(r"(.+?[.!?;:])(\s+|$)", re.S)


class SentenceChunker:
    """Collects streamed text and releases whole sentences, so speech can start
    before Claude has finished writing."""

    def __init__(self) -> None:
        self.buf = ""

    def feed(self, text: str) -> Iterator[str]:
        """Add streamed text; yield each sentence that is now complete."""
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
        """Yield whatever is left once the reply has finished."""
        rest, self.buf = self.buf.strip(), ""
        if rest:
            yield rest
