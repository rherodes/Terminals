"""Command line: `computer run | link | unlink | status | say | devices`."""

from __future__ import annotations

import argparse
import sys

import anthropic

from . import auth
from .config import CONFIG_FILE, load_settings


def run(args: argparse.Namespace) -> int:
    from .brain import RESET_PHRASES, Brain, SentenceChunker
    from .listener import Listener
    from .voice import Speaker

    settings = load_settings()
    if args.no_web:
        settings.web_search = False

    if auth.check_link() != 0:
        return 1

    speaker = Speaker(settings)
    speaker.load()
    brain = Brain(auth.make_client(), settings)
    listener = Listener(settings, is_muted=speaker.busy.is_set)

    wake = settings.wake_word.capitalize()
    print(f"\nOnline. Say \"{wake}, ...\" followed by your request. Ctrl+C to quit.\n")
    speaker.say("Computer online.")
    speaker.wait()

    try:
        for event in listener.events():
            if event.kind == "wake":
                speaker.chirp("listening")
                continue
            if event.kind == "timeout":
                speaker.chirp("cancel")
                continue

            request = event.text
            print(f"> {wake}, {request}")
            if RESET_PHRASES.match(request):
                brain.reset()
                speaker.say("Conversation cleared.")
                continue

            speaker.chirp("working")
            chunker = SentenceChunker()
            printed = []

            def on_text(text: str) -> None:
                printed.append(text)
                print(text, end="", flush=True)
                for sentence in chunker.feed(text):
                    speaker.say(sentence)

            try:
                status = brain.ask(request, on_text)
            except anthropic.AuthenticationError:
                status = "auth"
            except anthropic.RateLimitError:
                status = "rate"
            except anthropic.APIStatusError as e:
                print(f"\n[claude] {e.status_code}: {e.message}")
                status = "error"
            except anthropic.APIConnectionError:
                status = "offline"

            for sentence in chunker.flush():
                speaker.say(sentence)
            print()

            spoken_failure = {
                "refusal": "Unable to comply.",
                "incomplete": "Unable to complete the request in the time available.",
                "auth": "Authorization failed. Link a Claude account and try again.",
                "rate": "Request limit reached. Please wait and try again.",
                "offline": "Unable to reach the network.",
                "error": "Unable to comply. A system error occurred.",
            }.get(status)
            if spoken_failure:
                speaker.chirp("error")
                speaker.say(spoken_failure)
            elif not "".join(printed).strip():
                speaker.say("Affirmative.")
            # Wait until the answer has been spoken before listening again.
            speaker.wait()
    except KeyboardInterrupt:
        print("\nOffline.")
    return 0


def say(args: argparse.Namespace) -> int:
    from .voice import Speaker, save_wav

    settings = load_settings()
    speaker = Speaker(settings)
    speaker.load()
    text = " ".join(args.text) or "Working. Request acknowledged. All systems are functioning within normal parameters."
    if args.out:
        audio, sr = speaker.synthesize(text)
        save_wav(args.out, audio, sr)
        print(f"Wrote {args.out}")
    else:
        speaker.chirp("listening")
        speaker.say(text)
        speaker.wait()
    return 0


def devices(_: argparse.Namespace) -> int:
    import sounddevice as sd

    print(sd.query_devices())
    print("\nSet input_device / output_device in", CONFIG_FILE, "to a name or index.")
    return 0


def main() -> None:
    p = argparse.ArgumentParser(prog="computer", description="Claude-powered, always-listening voice assistant.")
    sub = p.add_subparsers(dest="cmd")

    r = sub.add_parser("run", help="Start listening for \"Computer, ...\" (default)")
    r.add_argument("--no-web", action="store_true", help="Disable web search")
    r.set_defaults(func=run)

    link = sub.add_parser("link", help="Link a Claude account")
    link.add_argument("--api-key", action="store_true",
                      help="Store an API key in the system keychain instead of browser sign-in")
    link.set_defaults(func=lambda a: auth.link_with_api_key() if a.api_key
                      else (auth.link_with_browser() or auth.check_link()))

    sub.add_parser("unlink", help="Remove the stored API key").set_defaults(func=lambda a: auth.unlink())
    sub.add_parser("status", help="Check the Claude account link").set_defaults(func=lambda a: auth.check_link())

    s = sub.add_parser("say", help="Test the voice")
    s.add_argument("text", nargs="*")
    s.add_argument("--out", help="Write a WAV file instead of playing")
    s.set_defaults(func=say)

    sub.add_parser("devices", help="List audio devices").set_defaults(func=devices)

    args = p.parse_args()
    if not args.cmd:
        args = p.parse_args(["run", *sys.argv[1:]])
    sys.exit(args.func(args))
