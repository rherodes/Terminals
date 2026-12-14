# Ship Computer

An always-listening voice assistant powered by Claude. Say **"Computer, …"** and it answers
aloud in the calm, precise voice of a synthetic officer.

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
| Voice | [Piper](https://github.com/rhasspy/piper) neural TTS + an effects chain | On your machine, offline |
| Devices (optional) | Smart-home commands through [IFTTT](https://ifttt.com) Webhooks | IFTTT |
| Cameras (optional) | Camera pictures and MJPEG feeds on the status display | Your local network |
| Pictures | Images found with web search, shown on the status display | Fetched from the web by your machine |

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

### Raspberry Pi

On a Raspberry Pi 4 or 5 running **64-bit** Raspberry Pi OS (Bookworm or newer), a setup
script does everything:

```bash
git clone <this repository> && cd Terminals
./scripts/setup-raspberry-pi.sh            # interactive; add --yes to accept the defaults
./scripts/setup-raspberry-pi.sh --dry-run  # see what it would do first
```

It checks the system, then:

1. installs PortAudio and the ALSA tools, and creates `.venv` with the app
2. downloads the speech model and both voices
3. installs the Antonio font for the status display
4. finds your USB microphone and speaker. On Raspberry Pi OS Lite it saves them to
   `config.toml`; with a desktop, you pick them in the volume menu.
5. offers a record-and-playback test and a voice sample
6. links your Claude account with an API key. The key is stored in a private file, so the
   computer can start at boot.
7. can start the computer at boot (a systemd user service) and, on the desktop, open the
   status display full screen

Each step is safe to run again. Afterwards, manage it with
`systemctl --user {start|stop|status} ship-computer`, and read its logs with
`journalctl --user -u ship-computer -f`.

## Link your Claude account

```bash
computer link            # browser sign-in (recommended)
computer link --api-key  # or paste an API key; it's stored in your OS keychain
computer link --api-key --file  # store the key in a private file instead (for services)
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
computer say --style ship "Test"       # hear the other voice style
computer display  # preview the status display with simulated activity
computer ifttt    # list smart-home devices (see below)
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

voice_style = ""                # "officer" or "ship"; empty = match the persona
voice = ""                      # any Piper voice (https://rhasspy.github.io/piper-samples/); empty = the style's
speaking_rate = 0               # 0 = the style's rate; below 1 is slower
voice_pitch = 0                 # semitones added to the style's pitch; -1 undoes the officer's lift
voice_effects = true            # the style's effects chain
chirps = true

display = true                  # status page at http://127.0.0.1:8047/
display_host = "127.0.0.1"      # "0.0.0.0" to view it from other devices on your network
display_port = 8047
display_open_browser = true
show_images = true              # "show me a picture of ..." puts a web image on the display
image_timeout = 120             # seconds a picture stays up

memory = true                   # long-term memory bank
memory_path = ""                # default: memory.db in the app's data folder

input_device = ""               # name or index from `computer devices`
output_device = ""
vosk_model = "vosk-model-small-en-us-0.15"   # larger models are more accurate: https://alphacephei.com/vosk/models
```

## Personality

The default persona, `officer`, follows the
[Ship Computer Persona Bible](https://claude.ai/artifact/BVRj9DLwL3DP1EHbhJxWUc). It is a
precise, earnest, curious synthetic officer that speaks without contractions, leads with the
answer, and admits what it cannot do. It quietly hopes to understand people better, and
now and then mentions a human habit it is still learning, but it never claims to have
feelings or to be human. It is inspired by an android character's temperament,
but it never claims to be that character, quotes the show, or imitates an actor's voice. Its
system prompt and fixed spoken lines (startup, reset, errors) live in `ship_computer/persona.py`.

To switch back to the original terse ship computer, set `persona = "computer"` in
`config.toml`, or run `computer run --persona computer`. Set `user_name = "..."` to have the
officer address you by name now and then.

The officer speaks in its own voice; the `computer` persona keeps the ship-computer voice.
See [About the voice](#about-the-voice).

## Status display

When you run `computer`, a status page opens in your browser at http://127.0.0.1:8047/.
It's styled like a starship console: a black screen with rounded orange, peach and lavender
frames. It updates live and shows:

![Status display](docs/status-display.png)


- **State:** a large, color-coded word: Standby, Listening, Working, Responding or Alert
- **Audio input:** a level meter for the microphone
- **Request and response:** your words as they're recognized, and the reply as it streams in
- **Session:** persona, voice, model, effort, exchanges, and when the conversation clears
- **Memory bank:** episodes, facts, habits, synapses, pending consolidation, sleep cycle
- **Systems:** Claude link, response latency, web search, uptime, faults
- **Event log:** wake words, memory recalls and stores, searches, errors

To preview it without a microphone or account, run `computer display`, which plays simulated
activity.

It's laid out for a desktop screen and also for small displays such as an 800×480 Raspberry Pi
touchscreen. For a wall panel, open it full screen: `chromium --kiosk http://127.0.0.1:8047/`.

The page loads nothing from the internet and, by default, only this computer can open it. To
view it from a tablet on your network, set `display_host = "0.0.0.0"`. Anyone on that network
can then see your requests. Turn it off with `display = false` or `computer run --no-display`.

### Pictures from the web

Ask "Computer, show me a picture of the Andromeda galaxy" and a picture takes the place of the
panels, with its caption and the site it came from. "Computer, clear the display" takes it off;
it also closes by itself after two minutes (`image_timeout = 120`).

Claude can't draw, so the picture is always one found on the web. Claude looks for a source
with web search and passes either an image address or a page about the subject; for a page,
the app uses the page's main picture, the one sites declare for link previews (encyclopedia
articles almost always have one). Most requests for a thing, a place, an animal or a famous
artwork work. Claude can't see the result, so it tells you where the picture came from rather
than what is in it. Occasionally a picture is only loosely related, or a site refuses; Claude
then says so, and may try one other source.

The app downloads the picture itself, with some care, because the address comes from the web:

- Only `http`/`https`, no passwords in addresses, at most 3 redirects, and no proxy.
- Every connection must reach a public internet address, checked on the connection itself,
  so a web page can't steer the computer at your router, cameras or anything else at home.
- The bytes must really be a JPEG, PNG, GIF or WebP image, up to 10 MB. SVG is refused.
- Only the latest picture is kept, in memory, and the display serves it only while it is on
  screen.

Pictures need the status display; with `display = false` or `show_images = false` Claude isn't
offered the tool. They work best with `web_search = true`.

## Memory bank

The computer remembers you between conversations. Its memory is a local SQLite database
(`memory.db` in the app's data folder), organized like human memory:

| Brain region | What it holds here |
|---|---|
| Prefrontal cortex | Working memory: the current conversation |
| Hippocampus | Episodic memory: every exchange, with a time stamp |
| Amygdala | A salience score on each episode: explicit "remember", personal and emotional content score higher |
| Neocortex | Semantic memory: lasting facts ("The crew member's sister Ana lives in Lisbon.") |
| Basal ganglia | Procedural memory: standing preferences ("prefers short answers"), always kept in mind |
| Synapses | Weighted links between memories that were formed or recalled together |

- **Encoding.** Every exchange is stored as an episode. Say "Computer, remember that …" and
  it stores a memory right away.
- **Recall.** Before each request, relevant memories and past exchanges are found by full-text
  search, ranked by relevance, retention and importance, and widened along strong synapses.
  They go to Claude as notes, not instructions. Recalling a memory strengthens it.
- **Forgetting.** Each memory fades on a forgetting curve, retention = e^(−t/S). Its
  stability S starts higher for important memories and grows each time it is recalled.
- **Consolidation ("sleep").** When a conversation ends (after 5 idle minutes, "Computer,
  reset", or quitting), Claude reviews the new episodes. It turns them into long-term memories
  and updates any that have changed ("moved to Denver" replaces "lives in Boston"). Faded
  trivia, and consolidated episodes older than 90 days, are then pruned.

You can also manage it by voice: "Computer, what do you remember about me?" and "Computer,
forget my old address" both work. Or from the command line:

```bash
computer memory                  # stats per region
computer memory list             # every memory, with importance and retention
computer memory search sister    # what a cue would recall
computer memory remember "The crew member is allergic to peanuts."
computer memory forget 12        # delete memory #12
computer memory consolidate      # run "sleep" now
computer memory wipe             # erase everything (asks to confirm)
```

Turn it off with `memory = false` in `config.toml`, or move it with `memory_path = "..."`.
Memories stay on your machine. The relevant ones are sent to Claude with each request, and
new episodes are sent during consolidation.

## Smart-home devices (IFTTT)

The computer can operate lights, plugs, thermostats and other devices through
[IFTTT](https://ifttt.com), which works with most smart-home brands. It can only fire the
commands you list. Anything else gets the usual "I am unable to control that."

1. **Make an applet for each command.** On IFTTT, create an applet: *If* **Webhooks** →
   "Receive a web request" with an event name such as `lights_on`, *then* your device's
   action, such as "Turn on the living room lights". Make one for each command you want.
   For a command that takes a number, such as a thermostat setting, use the Webhooks
   ingredient `Value1` in the action.
2. **Link your Webhooks key.** Find it at
   [ifttt.com/maker_webhooks/settings](https://ifttt.com/maker_webhooks/settings), in the
   URL after `/use/`. Then run:

   ```bash
   computer ifttt link          # saves it in the system keychain
   computer ifttt link --file   # or in a private file (Raspberry Pi, background service)
   ```

   An `IFTTT_KEY` environment variable also works.
3. **List the devices** in `config.toml`:

   ```toml
   [[device]]
   name = "living room lights"
   actions = { on = "lights_on", off = "lights_off" }

   [[device]]
   name = "thermostat"
   actions = { set = { event = "thermostat_set", value = "temperature in degrees Fahrenheit" } }

   [[device]]
   name = "garage door"
   actions = { open = "garage_open", close = "garage_close" }
   confirm = true               # asks "Please confirm" before acting
   ```

4. **Try it.**

   ```bash
   computer ifttt                                 # the key status and every device and action
   computer ifttt test "living room lights" on    # fire one directly, without Claude
   ```

   Then say "Computer, turn on the living room lights" or "Computer, set the thermostat to
   68."

How it behaves:

- Claude gets a `control_device` tool that only accepts the devices and actions in your
  config. Your config is also listed in the system prompt.
- For devices marked `confirm = true` (doors, locks, anything you'd rather not trigger by
  mistake), the computer asks you to confirm first and acts only on your next request. The
  check is enforced in the app as well as in the prompt. Even so, it rests on what Claude
  heard, so keep critical security devices behind their own app's safeguards.
- IFTTT only confirms that it *received* the event, not what the device did. So the
  computer says it has sent the command, never that the lights are on.
- Each command is one HTTPS request to `maker.ifttt.com` that carries your key, the event
  name and the optional value. Speech and memories are never sent to IFTTT.
- The event log on the status display shows each command sent.

`computer ifttt unlink` removes the key. Delete the `[[device]]` tables to turn device
control off.

### Cameras on the status display

Ask "Computer, show me the front door camera" and the camera's picture or live feed takes the
place of the panels on the status display. "Computer, close the camera" takes it off; it also
closes by itself after two minutes (`camera_timeout = 120` in `config.toml`). Claude can't
see the picture, so it only says that the camera is on the display.

IFTTT can only send commands; it can't return pictures or video. So give each camera the
addresses it, or your camera hub, already provides:

```toml
[[device]]
name = "front door camera"
camera = { snapshot = "http://192.168.1.50/snapshot.jpg", stream = "http://192.168.1.50/video.mjpg" }

[[device]]
name = "garage"
actions = { open = "garage_open", close = "garage_close" }   # IFTTT commands, as above
camera = { snapshot = "http://user:password@192.168.1.51/cgi-bin/snapshot.cgi" }
confirm = true
```

- `snapshot` is an address that returns one JPEG or PNG image. `stream` is an MJPEG video
  address. Either one is enough. "Live" uses the stream, or a fresh snapshot every second if
  there is no stream; "still" shows a snapshot refreshed every 10 seconds.
- Many cameras offer these directly; check the camera's manual for "snapshot URL" or
  "MJPEG". RTSP-only cameras (and cloud cameras such as Ring, Nest or Wyze) need a
  local hub that re-serves them as MJPEG or snapshots, such as
  [go2rtc](https://github.com/AlexxIT/go2rtc), [Frigate](https://frigate.video),
  docker-wyze-bridge, or Home Assistant.
- A username and password can go in the address (`http://user:password@...`); basic and
  digest sign-in both work. The app fetches the images itself, so camera addresses and
  passwords never reach the browser.
- A feed is served only while it is on screen, and only for the camera that was asked for;
  at any other time the display refuses camera requests. Keep `display_host = "127.0.0.1"`
  unless you want the feed visible to other devices on your network.

## About the voice

There are two voice styles. Each persona picks its own unless you set `voice_style`.

**Officer** (with the `officer` persona) is an android crew member speaking in the room. It
uses a clear American male voice, Piper's `en_US-ryan-high`, shaped to sound:

- **light:** raised one semitone to a slightly higher, lighter register, without changing
  the speed
- **even:** flat intonation and very regular, measured timing (Piper's pitch and
  phoneme-length variation turned well down), a touch slower than normal speech
- **deliberate:** a short, exact pause after each sentence
- **clean:** breaths and hiss between words faded to silence
- **precise:** rumble removed and a 3 to 5 kHz presence lift for crisp consonants
- **composed:** loudness gently evened out, so the delivery stays flat and uninflected
- **slightly synthetic:** a barely-there comb filter, and no room reverb

**Ship** (with the `computer` persona) is the ship's computer over its speakers. It uses a
clear female voice, `en_US-amy-medium`, slowed slightly, with an intercom tone, a faint
metallic edge and a small bright room reverb.

Both are evocations of a style, not clones of any actor's voice; the chirps are original
tones. The officer is tuned towards the traits of a calm android delivery, not modelled on
recordings of anyone. To adjust the sound, try another Piper voice: `en_US-joe-medium` or
`en_GB-alan-medium` for the officer, `en_US-lessac-medium` for the ship. You can also change
`speaking_rate` or `voice_pitch`, or turn `voice_effects` off.

## Tests

```bash
pip install pytest && pytest
```

The tests cover wake-word parsing, sentence streaming, text clean-up, the audio effects and
the Claude request loop (using a fake client), the persona's prompt and fixed lines, the memory bank (recall, forgetting, consolidation, tools), and the status display (state, server, live updates). They need no microphone, speakers or network.

## Run it at login (optional)

- **macOS:** add a LaunchAgent that runs `/path/to/.venv/bin/computer`.
- **Linux:** add a `systemd --user` service with `ExecStart=/path/to/.venv/bin/computer`.
- **Windows:** in Task Scheduler, add a task that runs `.venv\Scripts\computer.exe` at log on.
