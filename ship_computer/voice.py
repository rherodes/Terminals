"""Speech output, in one of two voice styles.

Both use a stock Piper neural voice, run locally, shaped by an effects chain.

"officer" (used with the officer persona): an android crew member in the room.
  * a clear male voice (en_US-ryan-high), raised one semitone for a brighter,
    lighter tone, at unchanged speed
  * flat, even intonation: low prosody variation in Piper
  * precise, regular timing: very low phoneme-duration variation, slightly
    unhurried, with a short, exact pause after every sentence
  * no breath noise: a gentle gate silences everything between words
  * crisp diction: a presence lift, rumble removed
  * evened-out loudness, for a composed, uninflected delivery
  * a barely-there comb filter for a faint synthetic edge; no room reverb

"ship" (used with the computer persona): the ship's computer over its speakers.
  * a clear female voice (en_US-amy-medium), slightly slowed
  * band-limited "intercom" tone, a faint metallic comb, a small bright room

These are styles, not copies of any real person's voice: they are tuned to
traits of a delivery (pitch, evenness, timing, clarity), not modelled on
recordings of anyone. Override the Piper voice
in config.toml (`voice = "..."`); see https://rhasspy.github.io/piper-samples/
"""

from __future__ import annotations

import queue
import re
import threading
from collections.abc import Callable
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path

import numpy as np
from scipy import signal

from .config import DATA_DIR, Settings, device_arg

# ---------------------------------------------------------------- effects --


def _ship_computer_fx(audio: np.ndarray, sr: int) -> np.ndarray:
    """Apply the ship-computer effects chain to mono float audio in [-1, 1]."""
    x = audio.astype(np.float32)

    # Intercom band: high-pass ~170 Hz, low-pass ~7 kHz, plus a gentle presence lift.
    sos = signal.butter(2, [170, min(7000, sr * 0.45)], btype="bandpass", fs=sr, output="sos")
    x = signal.sosfilt(sos, x).astype(np.float32)
    peak = signal.butter(2, [2200, 4200], btype="bandpass", fs=sr, output="sos")
    x = x + 0.25 * signal.sosfilt(peak, x).astype(np.float32)

    # Faint static comb filter (~3.1 ms) gives a slightly synthetic, metallic edge.
    d = int(0.0031 * sr)
    comb = np.copy(x)
    comb[d:] += 0.22 * x[:-d]
    x = comb

    # Small bright room: a handful of early reflections with a short decaying tail.
    tail = int(0.35 * sr)
    ir = np.zeros(tail, dtype=np.float32)
    ir[0] = 1.0
    rng = np.random.default_rng(1701)  # fixed seed: same "room" every time
    for ms, gain in ((11, 0.32), (17, 0.26), (23, 0.21), (31, 0.17), (43, 0.12), (59, 0.08)):
        ir[int(ms * sr / 1000)] += gain
    t = np.arange(tail) / sr
    ir += (rng.standard_normal(tail) * np.exp(-t / 0.07) * 0.035).astype(np.float32)
    x = signal.fftconvolve(x, ir)[: len(x) + int(0.12 * sr)].astype(np.float32)

    # Normalise with a little headroom.
    m = float(np.max(np.abs(x))) or 1.0
    return (x / m * 0.85).astype(np.float32)


def _breath_gate(x: np.ndarray, sr: int, floor_db: float = -34.0) -> np.ndarray:
    """Downward expander: fade out what is far quieter than speech (breaths, hiss).

    Below `floor_db` relative to the loudest passage, the level falls off three
    times as fast, so pauses become clean silence while words are untouched.
    """
    win = max(1, int(0.01 * sr))
    env = np.sqrt(np.convolve(x * x, np.ones(win) / win, mode="same")) + 1e-9
    threshold = float(np.max(env)) * 10 ** (floor_db / 20)
    gain = np.clip(env / threshold, 0.0, 1.0) ** 2
    smooth = max(1, int(0.015 * sr))  # 15 ms, so the gate never clicks
    gain = np.convolve(gain, np.ones(smooth) / smooth, mode="same")
    return (x * gain).astype(np.float32)


def shift_pitch(audio: np.ndarray, factor: float) -> np.ndarray:
    """Raise (factor > 1) or lower the pitch by resampling; also shortens by `factor`.

    The Speaker synthesises `factor` times slower first, so speed is unchanged.
    """
    if abs(factor - 1.0) < 1e-3 or audio.size == 0:
        return audio
    ratio = Fraction(factor).limit_denominator(200)
    return signal.resample_poly(audio, ratio.denominator, ratio.numerator).astype(np.float32)


def _officer_fx(audio: np.ndarray, sr: int) -> np.ndarray:
    """Android-officer chain: crisp, even and composed, with a faint synthetic edge."""
    x = audio.astype(np.float32)

    # Silence breaths and noise between words: a clean, synthetic delivery.
    x = _breath_gate(x, sr)

    # Remove rumble; lift 3-5 kHz for precise consonants.
    x = signal.sosfilt(signal.butter(2, 90, btype="highpass", fs=sr, output="sos"), x).astype(np.float32)
    presence = signal.butter(2, [3000, min(5200, sr * 0.45)], btype="bandpass", fs=sr, output="sos")
    x = x + 0.3 * signal.sosfilt(presence, x).astype(np.float32)

    # Even out loudness (a slow envelope follower): an uninflected, composed delivery.
    win = max(1, int(0.08 * sr))
    env = np.sqrt(np.convolve(x * x, np.ones(win) / win, mode="same")) + 1e-4
    target = float(np.percentile(env, 90))
    gain = np.clip(target / env, 0.5, 2.0) ** 0.6
    x = x * gain.astype(np.float32)

    # A barely-there static comb (1.7 ms) for a faint synthetic sheen.
    d = int(0.0017 * sr)
    comb = np.copy(x)
    comb[d:] += 0.1 * x[:-d]

    # Soft limiter, then normalise.
    y = np.tanh(comb * 1.4).astype(np.float32)
    m = float(np.max(np.abs(y))) or 1.0
    return (y / m * 0.85).astype(np.float32)


@dataclass(frozen=True)
class VoiceStyle:
    """A Piper voice, its synthesis settings, and the effects chain applied after it."""

    voice: str
    speaking_rate: float  # >1 is faster
    noise_scale: float  # lower = steadier timbre and flatter intonation
    noise_w_scale: float  # lower = more regular timing
    fx: Callable[[np.ndarray, int], np.ndarray]
    pitch: float = 0.0  # semitones up (+) or down (-), at unchanged speed
    pause: float = 0.0  # seconds of silence after each sentence


VOICE_STYLES = {
    "officer": VoiceStyle("en_US-ryan-high", 0.96, 0.3, 0.2, _officer_fx, pitch=1.0, pause=0.18),
    "ship": VoiceStyle("en_US-amy-medium", 0.93, 0.5, 0.6, _ship_computer_fx),
}

# The style used when voice_style is not set in config.toml.
PERSONA_VOICE_STYLE = {"officer": "officer", "computer": "ship"}


def resolve_style(settings: Settings) -> tuple[VoiceStyle, str, float]:
    """The voice style, Piper voice and speaking rate, after config overrides.

    (The pitch is the style's plus settings.voice_pitch; see Speaker.)"""
    name = settings.voice_style or PERSONA_VOICE_STYLE.get(settings.persona, "ship")
    if name not in VOICE_STYLES:
        raise SystemExit(f"Unknown voice_style '{name}'. Choose one of: {', '.join(VOICE_STYLES)}")
    style = VOICE_STYLES[name]
    return style, settings.voice or style.voice, settings.speaking_rate or style.speaking_rate


# ----------------------------------------------------------------- chirps --


def _tone(freqs: list[tuple[float, float]], sr: int, level: float = 0.28) -> np.ndarray:
    """A sequence of (frequency Hz, duration s) soft sine blips."""
    parts = []
    for f, dur in freqs:
        n = int(sr * dur)
        t = np.arange(n) / sr
        # 6 ms fade-in and 20 ms fade-out, so the blips do not click.
        env = np.minimum(1.0, np.minimum(t / 0.006, (dur - t) / 0.02)).clip(0, 1)
        wave = np.sin(2 * np.pi * f * t) + 0.3 * np.sin(2 * np.pi * 2 * f * t)
        parts.append((wave * env * level).astype(np.float32))
        parts.append(np.zeros(int(sr * 0.012), dtype=np.float32))
    return np.concatenate(parts)


CHIRP_SR = 22050
CHIRPS = {
    # Heard the wake word, listening for the request.
    "listening": _tone([(1320, 0.05), (1760, 0.07)], CHIRP_SR),
    # Request accepted, working on it.
    "working": _tone([(1175, 0.04), (1568, 0.04), (2093, 0.05)], CHIRP_SR, 0.2),
    # Something went wrong / unable to comply.
    "error": _tone([(880, 0.09), (622, 0.14)], CHIRP_SR),
    # Gave up waiting for a request.
    "cancel": _tone([(1568, 0.04), (1046, 0.06)], CHIRP_SR, 0.18),
}

# ------------------------------------------------------------ text tidying --

# Markdown and links Claude might still write, and what to replace each with.
_MD = [
    (re.compile(r"```.*?```", re.S), " "),
    (re.compile(r"`([^`]*)`"), r"\1"),
    (re.compile(r"!\[[^\]]*\]\([^)]*\)"), " "),
    (re.compile(r"\[([^\]]+)\]\([^)]*\)"), r"\1"),
    (re.compile(r"https?://\S+"), " "),
    (re.compile(r"^\s{0,3}#{1,6}\s*", re.M), ""),
    (re.compile(r"^\s*[-*+•]\s+", re.M), ""),
    (re.compile(r"(\*\*|__|\*|_)(?=\S)(.+?)(?<=\S)\1"), r"\2"),
    (re.compile(r"\s+"), " "),
]


def speakable(text: str) -> str:
    """Strip markdown, code and URLs so they are not read out."""
    for pattern, repl in _MD:
        text = pattern.sub(repl, text)
    return text.strip()


# ---------------------------------------------------------------- speaker --


class Speaker:
    """Speaks text in order on a background thread.

    `busy` is set while speech is queued or playing, so the microphone can be
    ignored and the computer does not hear itself. Chirps do not set it: they are
    short tones the recogniser does not take for words, and muting for them would
    cut off the request that follows "Computer" (unmuting resets the recogniser).
    """

    def __init__(self, settings: Settings):
        self.settings = settings
        self.out_device = device_arg(settings.output_device)
        self.style, self.voice_name, self.rate = resolve_style(settings)
        # Pitch factor: the style's shift plus voice_pitch from config.toml, in semitones.
        self.pitch_factor = 2 ** ((self.style.pitch + settings.voice_pitch) / 12)
        self._voice = None
        self._syn_config = None
        # Items to play, in order: ("say", text) or ("chirp", name).
        self._q: queue.Queue[tuple[str, object] | None] = queue.Queue()
        self.busy = threading.Event()
        self._pending = 0  # speech items queued or playing; busy is set while > 0
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._run, name="speaker", daemon=True)

    # -- setup --

    def load(self) -> None:
        """Load the Piper voice (downloading it once) and start the playback thread."""
        from piper_tts import PiperVoice, SynthesisConfig
        from piper_tts.download_voices import download_voice

        voices_dir = DATA_DIR / "voices"
        voices_dir.mkdir(parents=True, exist_ok=True)
        name = self.voice_name
        model = voices_dir / f"{name}.onnx"
        if not model.exists():
            print(f"[voice] Downloading Piper voice '{name}' (one time)...")
            name = download_voice(name, voices_dir)
            model = voices_dir / f"{name}.onnx"
        self._voice = PiperVoice.load(model)
        self._syn_config = SynthesisConfig(
            # Piper: longer = slower. Synthesised pitch_factor times slower, then
            # resampled faster in synthesize(): higher pitch, same speed.
            length_scale=self.pitch_factor / max(0.5, self.rate),
            noise_scale=self.style.noise_scale,
            noise_w_scale=self.style.noise_w_scale,
        )
        self._thread.start()

    # -- public API --

    def say(self, text: str) -> None:
        """Queue text to be spoken. Returns at once."""
        text = speakable(text)
        if text:
            self._enqueue(("say", text))

    def chirp(self, name: str) -> None:
        """Queue one of the CHIRPS sounds, if chirps are enabled."""
        if self.settings.chirps and name in CHIRPS:
            self._enqueue(("chirp", name))

    def wait(self) -> None:
        """Block until everything queued has been spoken."""
        self._q.join()

    def synthesize(self, text: str) -> tuple[np.ndarray, int]:
        """Text to (audio in [-1, 1], sample rate), with the style's effects applied."""
        assert self._voice is not None, "call load() first"
        chunks = list(self._voice.synthesize(text, syn_config=self._syn_config))
        if not chunks:
            return np.zeros(0, dtype=np.float32), 22050
        sr = chunks[0].sample_rate
        audio = np.concatenate([c.audio_float_array for c in chunks]).astype(np.float32)
        audio = shift_pitch(audio, self.pitch_factor)  # always: the speed depends on it
        if self.settings.voice_effects:
            audio = self.style.fx(audio, sr)
        if self.style.pause:  # a measured pause before the next sentence
            audio = np.concatenate([audio, np.zeros(int(self.style.pause * sr), dtype=np.float32)])
        return audio, sr

    # -- internals --

    def _enqueue(self, item: tuple[str, object]) -> None:
        # Speech sets busy before the item is visible, so the mic is muted with no gap.
        if item[0] == "say":
            with self._lock:
                self._pending += 1
                self.busy.set()
        self._q.put(item)

    def _play(self, audio: np.ndarray, sr: int) -> None:
        if audio.size:
            import sounddevice as sd

            sd.play(audio, sr, device=self.out_device)
            sd.wait()

    def _run(self) -> None:
        """The playback thread: play queued items one after another, forever."""
        while True:
            item = self._q.get()
            try:
                kind, payload = item
                if kind == "chirp":
                    self._play(CHIRPS[payload], CHIRP_SR)
                else:
                    audio, sr = self.synthesize(payload)
                    self._play(audio, sr)
            except Exception as e:  # never let one bad sentence kill the voice
                print(f"[voice] {e}")
            finally:
                self._q.task_done()
                if item[0] == "say":
                    with self._lock:
                        self._pending -= 1
                        if self._pending == 0:
                            self.busy.clear()


def save_wav(path: Path, audio: np.ndarray, sr: int) -> None:
    """Write audio as a 16-bit WAV file (`computer say --out`)."""
    from scipy.io import wavfile

    wavfile.write(path, sr, (np.clip(audio, -1, 1) * 32767).astype(np.int16))
