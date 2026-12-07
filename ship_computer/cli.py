"""Command line: `computer run | link | unlink | status | say | devices`."""

from __future__ import annotations

import argparse
import sys

import anthropic

from . import auth
from .config import CONFIG_FILE, load_settings, memory_path


def run(args: argparse.Namespace) -> int:
    from .brain import RESET_PHRASES, Brain, SentenceChunker
    from .listener import Listener
    from .persona import get_persona
    from .voice import Speaker

    settings = load_settings()
    if args.no_web:
        settings.web_search = False
    if args.persona:
        settings.persona = args.persona
    lines = get_persona(settings.persona).lines

    if auth.check_link() != 0:
        return 1

    speaker = Speaker(settings)
    speaker.load()
    memory = None
    if settings.memory:
        from .memory import MemoryBank

        memory = MemoryBank(memory_path(settings))
    brain = Brain(auth.make_client(), settings, memory)
    listener = Listener(settings, is_muted=speaker.busy.is_set)

    wake = settings.wake_word.capitalize()
    print(f"\nOnline. Say \"{wake}, ...\" followed by your request. Ctrl+C to quit.\n")
    speaker.say(lines["startup"])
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
                speaker.say(lines["reset"])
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

            spoken_failure = lines.get(status) if status != "ok" else None
            if spoken_failure:
                speaker.chirp("error")
                speaker.say(spoken_failure)
            elif not "".join(printed).strip():
                speaker.say(lines["done"])
            # Wait until the answer has been spoken before listening again.
            speaker.wait()
    except KeyboardInterrupt:
        print()
    if memory is not None:
        try:
            print("Consolidating memories... (Ctrl+C to skip)")
            if (result := brain.sleep()) is not None:
                print(f"  {result['added']} memories formed from {result['episodes']} exchanges.")
        except KeyboardInterrupt:
            print("  Skipped; they will be consolidated next time.")
        memory.close()
    print("Offline.")
    return 0


def say(args: argparse.Namespace) -> int:
    from .voice import Speaker, save_wav

    settings = load_settings()
    if args.style:
        settings.voice_style = args.style
    speaker = Speaker(settings)
    speaker.load()
    print(f"Voice: {speaker.voice_name} ({settings.voice_style or 'matching the ' + settings.persona + ' persona'})")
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


def memory_cmd(args: argparse.Namespace) -> int:
    import time

    from .memory import MemoryBank

    settings = load_settings()
    path = memory_path(settings)
    bank = MemoryBank(path)
    now = time.time()
    action = args.action

    if action == "stats":
        print(f"Memory bank: {path}")
        for region, count in bank.stats().items():
            print(f"  {region:15} {count}")
    elif action == "list":
        for m in bank.all_memories():
            print(f"#{m.id:<4} {m.kind:10} importance {m.importance:.1f}  "
                  f"retention {m.retention(now):.2f}  recalled {m.recall_count}x  {m.content}")
    elif action == "search":
        found = bank.recall(" ".join(args.terms), reinforce=False)
        print(found.render(now) or "No matching memories.")
    elif action == "forget":
        for m in bank.forget([int(t) for t in args.terms]):
            print(f"Forgot #{m.id}: {m.content}")
    elif action == "remember":
        m = bank.remember(" ".join(args.terms), "semantic", 0.9)
        print(f"Stored #{m.id}: {m.content}")
    elif action == "consolidate":
        result = bank.consolidate(auth.make_client(), settings.model, settings.effort)
        print(f"{result['added']} memories formed ({result['replaced']} replaced) from "
              f"{result['episodes']} exchanges; {result['pruned']} items pruned.")
    elif action == "wipe":
        if input("Erase every memory and conversation record? Type 'erase' to confirm: ") == "erase":
            bank.wipe()
            print("Memory bank erased.")
        else:
            print("Nothing erased.")
    bank.close()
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
    r.add_argument("--persona", choices=["officer", "computer"], help="Override the configured persona")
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
    s.add_argument("--style", choices=["officer", "ship"], help="Try a voice style")
    s.set_defaults(func=say)

    mem = sub.add_parser("memory", help="Inspect or manage the memory bank")
    mem.add_argument("action", nargs="?", default="stats",
                     choices=["stats", "list", "search", "remember", "forget", "consolidate", "wipe"])
    mem.add_argument("terms", nargs="*", help="search words, text to remember, or memory IDs to forget")
    mem.set_defaults(func=memory_cmd)

    sub.add_parser("devices", help="List audio devices").set_defaults(func=devices)

    args = p.parse_args()
    if not args.cmd:
        args = p.parse_args(["run", *sys.argv[1:]])
    sys.exit(args.func(args))
