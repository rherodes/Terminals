"""Tests for the parts that run without a microphone, speakers or network."""

from types import SimpleNamespace

import numpy as np

from ship_computer.brain import RESET_PHRASES, Brain, SentenceChunker
from ship_computer.config import Settings
from ship_computer.listener import WakeWordParser
from ship_computer.voice import CHIRPS, _ship_computer_fx, speakable


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def test_request_in_one_breath():
    p = WakeWordParser()
    assert p.partial("computer").kind == "wake"
    e = p.final("computer what time is it")
    assert (e.kind, e.text) == ("request", "what time is it")


def test_ignores_speech_without_wake_word():
    p = WakeWordParser()
    assert p.partial("what time is it") is None
    assert p.final("what time is it") is None
    assert p.final("my computer is slow") is None  # must *begin* with the wake word


def test_bare_wake_word_then_request():
    clock = Clock()
    p = WakeWordParser(follow_up_seconds=8, clock=clock)
    assert p.final("computer").kind == "wake"  # no partial chirp happened, so chirp now
    clock.t = 3
    e = p.final("set a course for home")
    assert (e.kind, e.text) == ("request", "set a course for home")


def test_bare_wake_word_does_not_chirp_twice():
    p = WakeWordParser()
    assert p.partial("computer").kind == "wake"
    assert p.final("computer") is None


def test_follow_up_times_out():
    clock = Clock()
    p = WakeWordParser(follow_up_seconds=8, clock=clock)
    p.final("computer")
    clock.t = 9
    assert p.timed_out() is True
    assert p.timed_out() is False
    assert p.final("tea earl grey hot") is None


def test_filler_before_wake_word():
    e = WakeWordParser().final("uh computer status report")
    assert e.text == "status report"


def test_custom_wake_word():
    e = WakeWordParser("jarvis").final("jarvis lights")
    assert e.text == "lights"


def test_reset_phrases():
    assert RESET_PHRASES.match("reset")
    assert RESET_PHRASES.match("new conversation")
    assert not RESET_PHRASES.match("what is a reset button")


def test_sentence_chunker_streams_sentences():
    c = SentenceChunker()
    out = []
    for piece in ["The warp core ", "is stable. Output is 98", ".5 percent. All", " systems nominal"]:
        out += list(c.feed(piece))
    out += list(c.flush())
    assert out == ["The warp core is stable.", "Output is 98.5 percent.", "All systems nominal"]


def test_speakable_strips_markdown():
    text = "## Status\n- **Shields** at `100%`\n- See [docs](https://x.y) or https://a.b"
    assert speakable(text) == "Status Shields at 100% See docs or"


def test_effects_chain_shapes_audio():
    sr = 22050
    t = np.arange(sr) / sr
    audio = (0.5 * np.sin(2 * np.pi * 440 * t)).astype(np.float32)
    out = _ship_computer_fx(audio, sr)
    assert out.dtype == np.float32
    assert len(out) > len(audio)  # reverb tail
    assert np.max(np.abs(out)) <= 0.86
    for chirp in CHIRPS.values():
        assert chirp.size and np.max(np.abs(chirp)) < 0.5


# --- Brain with a fake Claude client -------------------------------------------

class FakeStream:
    def __init__(self, texts, stop_reason="end_turn"):
        self.texts, self.stop_reason = texts, stop_reason

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def __iter__(self):
        for t in self.texts:
            yield SimpleNamespace(type="text", text=t)
        yield SimpleNamespace(type="content_block_stop")

    def get_final_message(self):
        content = [SimpleNamespace(type="text", text="".join(self.texts))]
        return SimpleNamespace(content=content, stop_reason=self.stop_reason, container=None)


class FakeClient:
    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []
        self.beta = SimpleNamespace(messages=SimpleNamespace(stream=self._stream))

    def _stream(self, **kwargs):
        self.calls.append({**kwargs, "messages": list(kwargs["messages"])})
        return self.replies.pop(0)


def test_brain_streams_and_keeps_history():
    client = FakeClient([FakeStream(["Affirm", "ative."]), FakeStream(["Done."])])
    brain = Brain(client, Settings())
    got = []
    assert brain.ask("lights", got.append) == "ok"
    assert "".join(got).strip() == "Affirmative."
    call = client.calls[0]
    assert call["model"] == "claude-opus-5-5"
    assert call["fallbacks"] == "default"
    assert call["output_config"] == {"effort": "low"}
    assert call["tools"][0]["type"] == "web_search_20260318"
    brain.ask("again", got.append)
    roles = [m["role"] for m in client.calls[1]["messages"]]
    assert roles == ["user", "assistant", "user"]


def test_brain_resumes_pause_turn_and_reports_refusal():
    client = FakeClient([FakeStream(["Searching."], "pause_turn"), FakeStream([""], "refusal")])
    brain = Brain(client, Settings())
    assert brain.ask("q", lambda t: None) == "refusal"
    assert len(client.calls) == 2
    # The paused assistant turn is passed back unchanged before resuming.
    assert [m["role"] for m in client.calls[1]["messages"]] == ["user", "assistant"]


def test_brain_starts_fresh_after_idle():
    client = FakeClient([FakeStream(["A."]), FakeStream(["B."])])
    s = Settings(conversation_timeout=0)
    brain = Brain(client, s)
    brain.ask("one", lambda t: None)
    brain.last_used -= 1
    brain.ask("two", lambda t: None)
    assert len(client.calls[1]["messages"]) == 1
    assert brain.messages[0]["content"].endswith("two")


# --- Persona -------------------------------------------------------------------

import re

import pytest

from ship_computer.persona import PERSONAS, get_persona

CONTRACTION = re.compile(r"\b\w+'(t|re|s|ll|ve|m|d)\b", re.I)


def test_officer_is_default_and_drives_the_prompt():
    client = FakeClient([FakeStream(["Done."])])
    brain = Brain(client, Settings())
    brain.ask("x", lambda t: None)
    system = client.calls[0]["system"][0]["text"]
    assert system == PERSONAS["officer"].system_prompt
    assert "no contractions" in system


def test_officer_fixed_lines_have_no_contractions():
    for key, line in PERSONAS["officer"].lines.items():
        assert not CONTRACTION.search(line), (key, line)


def test_every_persona_has_every_line():
    keys = set(PERSONAS["officer"].lines)
    for persona in PERSONAS.values():
        assert set(persona.lines) == keys
    assert {"startup", "done", "reset", "refusal", "incomplete", "auth", "rate", "offline", "error"} == keys


def test_user_name_and_persona_switch():
    s = Settings(persona="computer", user_name="Riley")
    brain = Brain(FakeClient([]), s)
    assert brain.system_prompt.startswith(PERSONAS["computer"].system_prompt)
    assert "Riley" in brain.system_prompt


def test_unknown_persona_is_a_clear_error():
    with pytest.raises(SystemExit):
        get_persona("pirate")


# --- Voice styles --------------------------------------------------------------

from ship_computer.voice import VOICE_STYLES, _officer_fx, resolve_style


def test_voice_style_follows_persona_and_overrides():
    style, voice, rate = resolve_style(Settings())
    assert style is VOICE_STYLES["officer"] and voice == "en_US-ryan-high" and rate == style.speaking_rate
    style, voice, _ = resolve_style(Settings(persona="computer"))
    assert style is VOICE_STYLES["ship"] and voice == "en_US-amy-medium"
    style, voice, rate = resolve_style(Settings(voice_style="ship", voice="en_GB-alan-medium", speaking_rate=0.9))
    assert style is VOICE_STYLES["ship"] and voice == "en_GB-alan-medium" and rate == 0.9
    with pytest.raises(SystemExit):
        resolve_style(Settings(voice_style="klingon"))


def test_officer_fx_evens_out_loudness():
    sr = 22050
    t = np.arange(sr) / sr
    loud_quiet = np.concatenate([0.8 * np.sin(2 * np.pi * 220 * t[: sr // 2]),
                                 0.1 * np.sin(2 * np.pi * 220 * t[: sr // 2])]).astype(np.float32)
    out = _officer_fx(loud_quiet, sr)
    assert out.dtype == np.float32 and len(out) == len(loud_quiet)
    rms = lambda a: float(np.sqrt(np.mean(a * a)))  # noqa: E731
    before = rms(loud_quiet[: sr // 2]) / rms(loud_quiet[sr // 2:])
    after = rms(out[2000: sr // 2]) / rms(out[sr // 2 + 2000:])
    assert after < before * 0.6  # quiet passages brought up, loud ones held down
    assert np.max(np.abs(out)) <= 0.86


# --- Wake word, then a pause, then the request (with the chirp playing) ---------

def test_wake_word_pause_request_with_partial_chirp():
    clock = Clock()
    p = WakeWordParser(follow_up_seconds=8, clock=clock)
    assert p.partial("computer").kind == "wake"  # chirp while still talking
    assert p.final("computer") is None  # already chirped; now waiting
    assert p.awaiting
    clock.t = 2
    e = p.final("what time is it")
    assert (e.kind, e.text) == ("request", "what time is it")


def test_chirp_noise_is_not_a_request():
    clock = Clock()
    p = WakeWordParser(follow_up_seconds=8, clock=clock)
    assert p.final("computer the").kind == "wake"  # filler heard from the chirp
    clock.t = 1
    assert p.final("uh") is None and p.awaiting  # more noise: still waiting
    clock.t = 3
    assert p.final("set a timer").text == "set a timer"
    clock.t = 20
    assert not p.timed_out()  # answered, so no timeout later


def test_noise_does_not_extend_the_wait():
    clock = Clock()
    p = WakeWordParser(follow_up_seconds=8, clock=clock)
    p.final("computer")
    clock.t = 7
    p.final("the")
    clock.t = 8.5
    assert p.timed_out()


def test_chirps_do_not_mute_the_microphone(monkeypatch):
    import threading

    from ship_computer.voice import Speaker

    speaker = Speaker(Settings())
    busy_while_playing = []
    played = threading.Event()

    def fake_play(audio, sr):
        busy_while_playing.append(speaker.busy.is_set())
        played.set()

    monkeypatch.setattr(speaker, "_play", fake_play)
    monkeypatch.setattr(speaker, "synthesize", lambda text: (np.zeros(10, dtype=np.float32), 22050))
    speaker._thread.start()

    speaker.chirp("listening")
    assert not speaker.busy.is_set()  # the mic keeps listening during a chirp
    speaker.wait()
    speaker.say("Affirmative.")
    assert speaker.busy.is_set()  # muted from the moment speech is queued
    speaker.wait()
    assert busy_while_playing == [False, True]
    assert not speaker.busy.is_set()


# --- Officer voice: pitch, breath gate, pauses -----------------------------------

def test_shift_pitch_raises_frequency_and_shortens():
    from ship_computer.voice import shift_pitch

    sr = 22050
    t = np.arange(sr) / sr
    tone = np.sin(2 * np.pi * 200 * t).astype(np.float32)
    factor = 2 ** (1 / 12)  # one semitone
    out = shift_pitch(tone, factor)
    assert abs(len(out) - sr / factor) < 30  # shorter by the factor...
    spectrum = np.abs(np.fft.rfft(out))
    peak_hz = np.argmax(spectrum) * sr / len(out)
    assert abs(peak_hz - 200 * factor) < 2  # ...and a semitone higher
    assert shift_pitch(tone, 1.0) is tone


def test_breath_gate_silences_pauses_but_keeps_words():
    from ship_computer.voice import _breath_gate

    sr = 22050
    rng = np.random.default_rng(0)
    word = 0.5 * np.sin(2 * np.pi * 180 * np.arange(sr // 2) / sr)
    breath = 0.003 * rng.standard_normal(sr // 2)  # about -44 dB below the word
    x = np.concatenate([word, breath, word]).astype(np.float32)
    y = _breath_gate(x, sr)
    mid = slice(sr // 2 + 2000, sr - 2000)
    assert np.sqrt(np.mean(y[mid] ** 2)) < 0.25 * np.sqrt(np.mean(x[mid] ** 2))
    words = slice(2000, sr // 2 - 2000)
    assert np.allclose(y[words], x[words], atol=0.01)


def test_officer_voice_keeps_speed_and_adds_a_pause(monkeypatch):
    from types import SimpleNamespace

    from ship_computer.voice import VOICE_STYLES, Speaker

    style = VOICE_STYLES["officer"]
    assert style.pitch > 0 and style.pause > 0
    assert style.noise_scale < 0.4 and style.noise_w_scale < 0.3  # flatter, more regular than before
    sr = 22050
    speaker = Speaker(Settings())  # officer persona -> officer style
    assert abs(speaker.pitch_factor - 2 ** (style.pitch / 12)) < 1e-9

    class FakeVoice:  # returns 1 s of tone per unit of length_scale, as Piper stretches speech
        def synthesize(self, text, syn_config):
            n = int(sr * syn_config.length_scale)
            yield SimpleNamespace(sample_rate=sr, audio_float_array=0.3 * np.sin(np.arange(n) / 10))

    speaker._voice = FakeVoice()
    speaker._syn_config = SimpleNamespace(length_scale=speaker.pitch_factor / speaker.rate)
    audio, rate = speaker.synthesize("Test.")
    spoken = len(audio) - int(style.pause * sr)
    assert abs(spoken - sr / speaker.rate) < 50  # pitch raised, duration unchanged
    assert not audio[-int(style.pause * sr):].any()  # then exact silence

    s = Settings(voice_pitch=-style.pitch)
    assert Speaker(s).pitch_factor == 1.0  # voice_pitch can undo the lift


def test_officer_aspires_to_understand_humans_without_claiming_to_be_one():
    from ship_computer.persona import OFFICER_PROMPT

    assert "Aspiration:" in OFFICER_PROMPT
    assert "never claim to have feelings or to be human" in OFFICER_PROMPT
