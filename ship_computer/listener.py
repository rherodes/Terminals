"""Always-on microphone listening for "Computer, ...".

Speech recognition runs entirely on this machine with Vosk, so nothing you say
leaves the computer unless it starts with the wake word. Only the request text
(never audio) is sent to Claude.
"""

from __future__ import annotations

import json
import math
import queue
import re
import time
import urllib.request
import zipfile
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

from .config import DATA_DIR, Settings, device_arg

SAMPLE_RATE = 16000  # Hz; what the small Vosk models expect
VOSK_URL = "https://alphacephei.com/vosk/models/{name}.zip"


def ensure_vosk_model(name: str) -> Path:
    """Path to the named Vosk model, downloading and unzipping it on first use."""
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


def mic_level(data: bytes) -> float:
    """Loudness of a block of 16-bit audio, mapped from -60..-10 dBFS to 0..1."""
    import numpy as np

    samples = np.frombuffer(data, dtype=np.int16).astype(np.float32)
    if samples.size == 0:
        return 0.0
    rms = float(np.sqrt(np.mean(samples * samples))) / 32768.0
    db = 20.0 * math.log10(rms + 1e-9)
    return min(1.0, max(0.0, (db + 60.0) / 50.0))


# Words the recogniser sometimes produces from noise (such as the computer's own
# chirp). A request made only of these is treated as no request.
_FILLER = {"the", "a", "an", "uh", "um", "huh", "hmm", "oh", "ah", "and", "but", "so"}


def _request_text(text: str) -> str:
    """The request, or "" if it is empty or only filler words."""
    text = text.strip()
    return "" if all(w in _FILLER for w in text.split()) else text


@dataclass
class WakeEvent:
    """Something the main loop should react to."""

    # "wake": heard a bare wake word (play the listening chirp)
    # "request": a full request; `text` is what followed the wake word
    # "timeout": a bare wake word was not followed by a request in time
    kind: str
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
        # Deadline for the request after a bare "Computer"; None when not waiting.
        self._awaiting_until: float | None = None
        # True once a partial result in the current utterance has produced "wake",
        # so the same utterance does not chirp twice.
        self._chirped = False
        # The value of _chirped for the utterance that just finished.
        self._chirped_before = False
        # Accept the wake word at the very start, optionally after a filler word
        # the recogniser sometimes hears ("uh computer", "the computer").
        self._re = re.compile(rf"^(?:(?:uh|um|ok|okay|hey|the|a)\s+)?{re.escape(self.wake)}\b[\s,]*(.*)$")

    def matches(self, text: str) -> bool:
        """Does this text begin with the wake word?"""
        return bool(self._re.match(text.lower().strip()))

    @property
    def awaiting(self) -> bool:
        """Waiting for a request after a bare wake word?"""
        return self._awaiting_until is not None and self.clock() < self._awaiting_until

    def timed_out(self) -> bool:
        """True once, when a bare wake word went unanswered."""
        if self._awaiting_until is not None and self.clock() >= self._awaiting_until:
            self._awaiting_until = None
            return True
        return False

    def partial(self, text: str) -> WakeEvent | None:
        """Handle an in-progress result. Returns "wake" as soon as the wake word is heard,
        so the chirp plays while the person is still talking."""
        text = text.lower().strip()
        if not self._chirped and not self.awaiting and self._re.match(text):
            self._chirped = True
            return WakeEvent("wake")
        return None

    def final(self, text: str) -> WakeEvent | None:
        """Handle a finished utterance. Returns a request, a wake, or None."""
        text = text.lower().strip()
        self._chirped_before = self._chirped
        self._chirped = False
        if not text:
            return None
        if self.awaiting:
            m = self._re.match(text)  # "Computer ... computer, what time is it?"
            request = _request_text(m.group(1) if m else text)
            if not request:
                return None  # only noise: keep waiting until the same deadline
            self._awaiting_until = None
            return WakeEvent("request", request)
        m = self._re.match(text)
        if not m:
            return None
        request = _request_text(m.group(1))
        if request:
            return WakeEvent("request", request)
        # A bare "Computer": listen for the request in the next utterance.
        self._awaiting_until = self.clock() + self.follow_up
        return None if self._chirped_before else WakeEvent("wake")

    def reset(self) -> None:
        """Forget any pending wake word."""
        self._awaiting_until = None
        self._chirped = False


class Listener:
    """Reads the microphone, runs Vosk on it, and turns the results into WakeEvents."""

    def __init__(self, settings: Settings, is_muted: Callable[[], bool]):
        from vosk import KaldiRecognizer, Model, SetLogLevel

        SetLogLevel(-1)  # silence Vosk's own logging
        self.settings = settings
        self.is_muted = is_muted
        self.model = Model(str(ensure_vosk_model(settings.vosk_model)))
        self._make_rec = lambda: KaldiRecognizer(self.model, SAMPLE_RATE)
        self.parser = WakeWordParser(settings.wake_word, settings.follow_up_seconds)
        # Audio blocks from the sound card's thread, consumed by events().
        self._audio: queue.Queue[bytes] = queue.Queue()
        # Optional hooks for the status display.
        self.on_level: Callable[[float], None] | None = None  # mic level, 0..1
        self.on_heard: Callable[[str], None] | None = None  # only speech addressed to the computer

    def _callback(self, indata, frames, time_info, status) -> None:
        """Called by sounddevice on its own thread for each block: just queue it."""
        self._audio.put(bytes(indata))

    def events(self) -> Iterator[WakeEvent]:
        """Yield wake events forever. Audio heard while muted is discarded."""
        import sounddevice as sd

        rec = self._make_rec()
        was_muted = False
        # 16-bit mono, 1600 samples per block = 0.1 s of audio.
        with sd.RawInputStream(samplerate=SAMPLE_RATE, blocksize=1600, dtype="int16",
                               channels=1, device=device_arg(self.settings.input_device),
                               callback=self._callback):
            while True:
                # Wake at least twice a second, even in silence, so timeouts fire.
                try:
                    data = self._audio.get(timeout=0.5)
                except queue.Empty:
                    data = None

                # While the computer is speaking, throw audio away so it never hears itself.
                if self.is_muted():
                    was_muted = True
                    if self.on_level:
                        self.on_level(0.0)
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
                if self.on_level:
                    self.on_level(mic_level(data))

                # AcceptWaveform is True when Vosk decides an utterance has ended.
                if rec.AcceptWaveform(data):
                    text = json.loads(rec.Result()).get("text", "")
                    event = self.parser.final(text)
                else:
                    text = json.loads(rec.PartialResult()).get("partial", "")
                    event = self.parser.partial(text)
                # Show words on the display only once they are addressed to the computer.
                if self.on_heard and text and (self.parser.awaiting or self.parser.matches(text)):
                    self.on_heard(text)
                if event:
                    yield event
