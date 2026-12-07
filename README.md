# Ship Computer

An always-listening voice assistant powered by Claude. Say **"Computer, …"** and it answers
aloud in a calm, precise starship-computer voice, in the character of a synthetic officer.

```
You:      Computer, is it going to rain cats and dogs today?
Computer: (chirp) No precipitation is forecast today. I assume you do not expect actual animals.
```

## How it works

| Stage | What runs | Where |
|---|---|---|
| Always-on listening | [Vosk](https://alphacephei.com/vosk/) speech recognition | On your machine, offline |
| Wake word | Only utterances that **begin with "Computer"** are acted on | On your machine |
| Answer | Claude (`claude-opus-5-5`), streamed, with optional web search | Claude API |
| Voice | [Piper](https://github.com/rhasspy/piper) neural TTS + a ship-computer effects chain | On your machine, offline |

Audio never leaves your computer. Speech that doesn't start with the wake word is thrown
away. Only the text of a "Computer, …" request is sent to Claude. The microphone is ignored
while the computer is speaking, so it doesn't hear itself.

You can say it all in one breath ("Computer, what's the weather in Paris?"), or say
"Computer", wait for the chirp, then give the request. Say **"Computer, reset"** (or "new
conversation") to clear the conversation. The conversation also clears itself after 5
minutes of silence.

## Install

You need Python 3.11+ and a microphone and speakers.

```bash
# System audio library
#   macOS:          brew install portaudio
#   Debian/Ubuntu:  sudo apt install libportaudio2
#   Windows:        nothing extra

python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -e .
```

The speech model (~40 MB) and voice (~60 MB) download automatically the first time you run it.

## Link your Claude account

```bash
computer link            # browser sign-in (recommended)
computer link --api-key  # or paste an API key; it's stored in your OS keychain
computer status          # check the link
computer unlink          # remove a stored key
```

`computer link` runs `ant auth login`, the Anthropic CLI's browser sign-in, and you pick your
account there. Install `ant` first: `brew install anthropics/tap/ant` on macOS, or see the
[CLI quickstart](https://platform.claude.com/docs/en/cli-sdks-libraries/cli/quickstart).
If you set the `ANTHROPIC_API_KEY` environment variable, the app uses that instead.

> **Which account?** Apps built on the Claude API sign in to a **Claude Console** account
> (platform.claude.com). Usage there is billed per request. A claude.ai Pro/Max chat
> subscription can't be used directly by third-party apps. Max, Ultra and Team plans include
> monthly API credits you can claim in claude.ai under Settings → Billing.

> If you use Claude Code on the same machine: when Claude Code warns that its own `/login`
> is expiring, run `/login` there. Otherwise Claude Code may switch to this Console
> sign-in and bill your Console organization.

## Run

```bash
computer          # start listening
computer say "All systems are functioning within normal parameters."   # test the voice
computer say --out sample.wav "Test"   # write the voice to a file
computer devices  # list microphones/speakers
```

## Configure

Create `config.toml` in your config folder. `computer devices` prints its path. On Linux it is
`~/.config/ship-computer/config.toml`, and on macOS `~/Library/Application Support/ship-computer/config.toml`.
Every setting is optional:

```toml
wake_word = "computer"
persona = "officer"             # or "computer"
user_name = ""                  # optional
location = "Seattle, WA"        # helps with weather and local questions
effort = "low"                  # low = fastest replies; "medium"/"high" think harder
web_search = true
conversation_timeout = 300      # seconds of silence before a fresh conversation

voice = "en_US-amy-medium"      # any Piper voice: https://rhasspy.github.io/piper-samples/
speaking_rate = 0.93            # below 1 is slower and more deliberate
voice_effects = true            # intercom tone + room reverb
chirps = true

input_device = ""               # name or index from `computer devices`
output_device = ""
vosk_model = "vosk-model-small-en-us-0.15"   # larger models are more accurate: https://alphacephei.com/vosk/models
```

## Personality

The default persona, `officer`, follows the
[Ship Computer Persona Bible](https://claude.ai/artifact/BVRj9DLwL3DP1EHbhJxWUc). It is a
precise, earnest, curious synthetic officer that speaks without contractions, leads with the
answer, and admits what it cannot do. It is inspired by an android character's temperament,
but it never claims to be that character, quotes the show, or imitates an actor's voice. Its
system prompt and fixed spoken lines (startup, reset, errors) live in `ship_computer/persona.py`.

To switch back to the original terse ship computer, set `persona = "computer"` in
`config.toml`, or run `computer run --persona computer`. Set `user_name = "..."` to have the
officer address you by name now and then.

The bible suggests two voices for the officer. You can keep the ship-computer voice (the
default), or give it a crew-member voice of its own:

```toml
voice = "en_US-ryan-high"   # or "en_GB-alan-medium"
speaking_rate = 0.95
voice_effects = false
```

## About the voice

The voice is meant to evoke a TNG-style ship's computer: a clear, even female voice with
unhurried pacing and a neutral, matter-of-fact way of speaking, coming over ship speakers.
It's built from three parts:

- a stock Piper voice, slowed slightly and made steadier
- an effects chain: a band-limited "intercom" tone, a faint metallic comb filter and a small
  bright room reverb
- a system prompt that keeps Claude terse and precise ("Affirmative.", "Unable to comply.",
  "Please specify.")

It isn't a clone of any actor's voice, and the chirps are original tones. To change the
sound, try other Piper voices (`en_US-lessac-medium` and `en_GB-jenny_dioco-medium` are good
candidates), adjust `speaking_rate`, or turn `voice_effects` off.

## Tests

```bash
pip install pytest && pytest
```

The tests cover wake-word parsing, sentence streaming, text clean-up, the audio effects and
the Claude request loop (using a fake client), and the persona's prompt and fixed lines. They need no microphone, speakers or network.

## Run it at login (optional)

- **macOS:** add a LaunchAgent that runs `/path/to/.venv/bin/computer`.
- **Linux:** add a `systemd --user` service with `ExecStart=/path/to/.venv/bin/computer`.
- **Windows:** in Task Scheduler, add a task that runs `.venv\Scripts\computer.exe` at log on.
