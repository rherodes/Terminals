"""Always-on microphone listening for "Computer, ...".

Speech recognition runs entirely on this machine with Vosk, so nothing you say
leaves the computer unless it starts with the wake word. Only the request text
(never audio) is sent to Claude.
"""

from __future__ import annotations

import json
import queue
import re
import time
import urllib.request
import zipfile
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

from .config import DATA_DIR, Settings, device_arg

SAMPLE_RATE = 16000
VOSK_URL = "https://alphacephei.com/vosk/models/{name}.zip"


def ensure_vosk_model(name: str) -> Path:
    models = DATA_DIR / "vosk"
    target = models / name
    if target.exists():
        return target
    models.mkdir(parents=True, exist_ok=True)
    zpath = models / f"{name}.zip"
    print(f"[listen] Downloading speech model '{name}' (one time, ~40 MB)...")
    urllib.request.urlretrieve(VOSK_URL.format(name=name), zpath)
    with zipfile.ZipFile(zpath) as z:
        z.extractall(models)
    zpath.unlink()
    return target


@dataclass
class WakeEvent:
    kind: str  # "wake" (heard the wake word) or "request" (full request text)
    text: str = ""


class WakeWordParser:
    """Turns a stream of recogniser results into wake events.

    Pure logic (no audio), so it can be tested on its own.
    """

    def __init__(self, wake_word: str = "computer", follow_up_seconds: float = 8.0,
                 clock: Callable[[], float] = time.monotonic):
        self.wake = wake_word.lower().strip()
        self.follow_up = follow_up_seconds
        self.clock = clock
        self._awaiting_until: float | None = None
        self._chirped = False
        self._chirped_before = False
        # Accept the wake word at the very start, optionally after a filler word
        # the recogniser sometimes hears ("uh computer", "the computer").
        self._re = re.compile(rf"^(?:(?:uh|um|ok|okay|hey|the|a)\s+)?{re.escape(self.wake)}\b[\s,]*(.*)$")

    @property
    def awaiting(self) -> bool:
        return self._awaiting_until is not None and self.clock() < self._awaiting_until

    def timed_out(self) -> bool:
        """True once, when a bare wake word went unanswered."""
        if self._awaiting_until is not None and self.clock() >= self._awaiting_until:
            self._awaiting_until = None
            return True
        return False

    def partial(self, text: str) -> WakeEvent | None:
        text = text.lower().strip()
        if not self._chirped and not self.awaiting and self._re.match(text):
            self._chirped = True
            return WakeEvent("wake")
        return None

    def final(self, text: str) -> WakeEvent | None:
        text = text.lower().strip()
        self._chirped_before = self._chirped
        self._chirped = False
        if not text:
            return None
        if self.awaiting:
            self._awaiting_until = None
            m = self._re.match(text)  # "Computer ... computer, what time is it?"
            request = m.group(1).strip() if m else text
            return WakeEvent("request", request) if request else None
        m = self._re.match(text)
        if not m:
            return None
        request = m.group(1).strip()
        if request:
            return WakeEvent("request", request)
        # A bare "Computer": listen for the request in the next utterance.
        self._awaiting_until = self.clock() + self.follow_up
        return None if self._chirped_before else WakeEvent("wake")

    def reset(self) -> None:
        self._awaiting_until = None
        self._chirped = False


class Listener:
    def __init__(self, settings: Settings, is_muted: Callable[[], bool]):
        from vosk import KaldiRecognizer, Model, SetLogLevel

        SetLogLevel(-1)
        self.settings = settings
        self.is_muted = is_muted
        self.model = Model(str(ensure_vosk_model(settings.vosk_model)))
        self._make_rec = lambda: KaldiRecognizer(self.model, SAMPLE_RATE)
        self.parser = WakeWordParser(settings.wake_word, settings.follow_up_seconds)
        self._audio: queue.Queue[bytes] = queue.Queue()

    def _callback(self, indata, frames, time_info, status) -> None:
        self._audio.put(bytes(indata))

    def events(self) -> Iterator[WakeEvent]:
        """Yield wake events forever. Audio heard while muted is discarded."""
        import sounddevice as sd

        rec = self._make_rec()
        was_muted = False
        with sd.RawInputStream(samplerate=SAMPLE_RATE, blocksize=4000, dtype="int16",
                               channels=1, device=device_arg(self.settings.input_device),
                               callback=self._callback):
            while True:
                try:
                    data = self._audio.get(timeout=0.5)
                except queue.Empty:
                    data = None

                if self.is_muted():
                    was_muted = True
                    continue
                if was_muted:  # drop anything the recogniser half-heard of our own voice
                    was_muted = False
                    rec = self._make_rec()
                    while not self._audio.empty():
                        self._audio.get_nowait()
                    continue

                if self.parser.timed_out():
                    yield WakeEvent("timeout")
                if data is None:
                    continue

                if rec.AcceptWaveform(data):
                    text = json.loads(rec.Result()).get("text", "")
                    event = self.parser.final(text)
                else:
                    text = json.loads(rec.PartialResult()).get("partial", "")
                    event = self.parser.partial(text)
                if event:
                    yield event
