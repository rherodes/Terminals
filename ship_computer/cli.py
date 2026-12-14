"""Command line: `computer run | link | unlink | status | say | memory | display | ifttt | devices`.

`run` (the default) is the main loop: it connects the listener, Claude, the
voice, the memory bank and the status display. Heavy imports happen inside each
command, so quick commands such as `status` start fast.
"""

from __future__ import annotations

import argparse
import sys

import anthropic

from . import auth
from .config import CONFIG_FILE, load_settings, memory_path


def start_display(settings, board):
    """Start the status display server, if enabled. Returns it, or None."""
    if not settings.display:
        return None
    from .display import DisplayServer

    try:
        server = DisplayServer(board, settings.display_host, settings.display_port).start()
    except OSError as e:
        print(f"[display] Could not start the status display on port {settings.display_port}: {e}")
        return None
    print(f"Status display: {server.url}")
    if settings.display_host not in ("127.0.0.1", "localhost"):
        print("[display] Warning: the display is reachable from your network and shows your requests"
              " and any camera you ask to see.")
    if settings.display_open_browser:
        import webbrowser

        webbrowser.open(server.url)
    return server


def run(args: argparse.Namespace) -> int:
    """`computer run`: listen for "Computer, ..." and answer until Ctrl+C."""
    import time

    from .brain import RESET_PHRASES, Brain, SentenceChunker
    from .display import StatusBoard
    from .listener import Listener
    from .persona import get_persona
    from .voice import Speaker

    # -- settings, with command-line overrides --
    settings = load_settings()
    if args.no_web:
        settings.web_search = False
    if args.persona:
        settings.persona = args.persona
    if args.no_display:
        settings.display = False
    if args.no_browser:
        settings.display_open_browser = False
    lines = get_persona(settings.persona).lines

    # -- status display first, so start-up problems show on it --
    board = StatusBoard(
        wake_word=settings.wake_word, persona=settings.persona, model=settings.model,
        effort=settings.effort, web_search=settings.web_search,
        conversation_timeout=settings.conversation_timeout, memory_enabled=settings.memory,
    )
    display = start_display(settings, board)

    if auth.check_link() != 0:
        board.update(state="alert", link="unauthorized", last_error="Not linked to a Claude account")
        return 1
    board.update(link="online")

    # -- the parts: voice, memory, Claude, microphone --
    speaker = Speaker(settings)
    speaker.load()
    board.update(voice=speaker.voice_name)
    memory = None
    if settings.memory:
        from .memory import MemoryBank

        memory = MemoryBank(memory_path(settings))
        board.update(memory=memory.stats())
    from .devices import load_hub

    device_hub = load_hub(settings.device, settings.camera_timeout)  # None unless [[device]] tables exist
    if device_hub is not None:
        board.log(f"{len(device_hub.devices)} IFTTT devices available.", "info")
        if display is not None:
            display.set_cameras(device_hub.cameras)  # the display fetches camera images itself
    images = None
    if display is not None and settings.show_images:
        from .images import ImageTool

        images = ImageTool(settings.image_timeout)  # pictures from the web, served by the display
        display.set_images(images)
    brain = Brain(auth.make_client(), settings, memory, device_hub, images)
    # The microphone is ignored whenever the speaker has anything to say.
    listener = Listener(settings, is_muted=speaker.busy.is_set)

    # -- report what the brain does on the status display --
    def on_brain_event(kind: str, **d) -> None:
        if kind == "recall" and (d["memories"] or d["episodes"]):
            board.log(f"Recalled {d['memories']} memories and {d['episodes']} past exchanges.", "memory")
        elif kind == "tool":
            board.log(f"{d['name'].capitalize()}: {d['result']}", "alert" if d["error"] else "memory")
            if memory is not None:
                board.update(memory=memory.stats())
        elif kind == "device":
            board.log(d["result"].split(". ")[0] + ".", "alert" if d["error"] else "claude")
        elif kind == "media":
            board.update(media=d["media"])
            board.log(f"Visual: {d['media']['device']}." if d["media"] else "Visual closed.", "info")
        elif kind == "image_failed":
            board.log(f"Image: {d['result']}", "alert")
        elif kind == "search":
            board.log("Searching the web.", "claude")
        elif kind == "encoded" and memory is not None:
            board.update(memory=memory.stats())
        elif kind == "reset":
            board.update(exchanges=0, last_exchange=0.0)
            board.log("Conversation cleared.", "info")
        elif kind == "sleep_start":
            board.update(sleeping=True)
            board.log("Sleep cycle: consolidating memories.", "memory")
        elif kind == "sleep_done":
            board.update(sleeping=False, memory=memory.stats() if memory else {})
            board.log(f"Sleep cycle complete: {d['added']} formed, {d['replaced']} replaced, "
                      f"{d['pruned']} pruned.", "memory")
        elif kind == "sleep_failed":
            board.update(sleeping=False)
            board.log("Sleep cycle postponed: " + d["error"], "alert")

    brain.on_event = on_brain_event
    listener.on_level = lambda level: board.update(level=round(level, 2))
    listener.on_heard = lambda text: board.update(heard=text)

    wake = settings.wake_word.capitalize()
    print(f"\nOnline. Say \"{wake}, ...\" followed by your request. Ctrl+C to quit.\n")
    board.update(state="speaking")
    board.log("Systems online.", "info")
    speaker.say(lines["startup"])
    speaker.wait()
    board.update(state="standby")

    # -- the main loop: one iteration per wake event --
    try:
        for event in listener.events():
            if event.kind == "wake":
                speaker.chirp("listening")
                board.update(state="listening", heard=settings.wake_word)
                board.log("Wake word detected.", "info")
                continue
            if event.kind == "timeout":
                speaker.chirp("cancel")
                board.update(state="standby", heard="")
                continue

            request = event.text
            print(f"> {wake}, {request}")
            board.update(state="processing", request=request, heard="", response="")
            if RESET_PHRASES.match(request):
                brain.reset()
                board.update(state="speaking", response=lines["reset"])
                speaker.say(lines["reset"])
                speaker.wait()
                board.update(state="standby")
                continue

            # Ask Claude. Each sentence is spoken as soon as it is complete.
            speaker.chirp("working")
            chunker = SentenceChunker()
            printed = []
            started = time.monotonic()

            def on_text(text: str) -> None:
                if not printed and text.strip():  # first words: record time to first text
                    board.update(latency_ms=int((time.monotonic() - started) * 1000))
                printed.append(text)
                print(text, end="", flush=True)
                board.append("response", text)
                for sentence in chunker.feed(text):
                    board.update(state="speaking")
                    speaker.say(sentence)

            # API errors become statuses with a matching spoken line in the persona.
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

            for sentence in chunker.flush():  # the last words, if they lacked punctuation
                board.update(state="speaking")
                speaker.say(sentence)
            print()

            spoken_failure = lines.get(status) if status != "ok" else None
            if spoken_failure:
                link = {"auth": "unauthorized", "offline": "offline"}.get(status, "online")
                board.update(state="alert", last_error=spoken_failure, link=link)
                board.log(spoken_failure, "alert")
                speaker.chirp("error")
                speaker.say(spoken_failure)
            else:
                board.update(link="online", last_error="", exchanges=brain.exchanges, last_exchange=time.time())
                board.log("Exchange complete.", "claude")
                if not "".join(printed).strip():  # e.g. only a tool was used
                    board.update(state="speaking", response=lines["done"])
                    speaker.say(lines["done"])
            # Wait until the answer has been spoken before listening again.
            speaker.wait()
            board.update(state="standby")
    except KeyboardInterrupt:
        print()
    # -- shutdown: a last sleep cycle, then close everything --
    if memory is not None:
        try:
            print("Consolidating memories... (Ctrl+C to skip)")
            if (result := brain.sleep()) is not None:
                print(f"  {result['added']} memories formed from {result['episodes']} exchanges.")
        except KeyboardInterrupt:
            print("  Skipped; they will be consolidated next time.")
        memory.close()
    board.update(state="offline", link="offline")
    if display is not None:
        display.stop()
    print("Offline.")
    return 0


def display_demo(args: argparse.Namespace) -> int:
    """`computer display`: show the status display with simulated activity."""
    import threading

    from .display import DisplayServer, StatusBoard, run_demo
    from .voice import resolve_style

    settings = load_settings()
    _, voice, _ = resolve_style(settings)
    board = StatusBoard(
        wake_word=settings.wake_word, persona=settings.persona, model=settings.model,
        effort=settings.effort, web_search=settings.web_search, voice=voice,
        conversation_timeout=settings.conversation_timeout,
    )
    try:
        server = DisplayServer(board, settings.display_host, args.port or settings.display_port).start()
    except OSError as e:
        print(f"Could not start the display: {e}. Try another port with --port.")
        return 1
    print(f"Status display preview (simulated activity): {server.url}\nCtrl+C to stop.")
    if not args.no_browser:
        import webbrowser

        webbrowser.open(server.url)
    stop = threading.Event()
    try:
        run_demo(board, stop)
    except KeyboardInterrupt:
        pass
    server.stop()
    return 0


def say(args: argparse.Namespace) -> int:
    """`computer say`: speak a test sentence, or write it to a WAV file with --out."""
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
    """`computer memory <action>`: inspect or manage the memory bank."""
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


def ifttt_cmd(args: argparse.Namespace) -> int:
    """`computer ifttt <action>`: set up and test smart-home devices."""
    from . import devices as dev

    if args.action == "link":
        return dev.link_key(args.file)
    if args.action == "unlink":
        return dev.unlink_key()
    hub = dev.load_hub(load_settings().device)
    if args.action == "list":
        print(f"IFTTT key: {'set' if dev.stored_key() else 'not set (run: computer ifttt link)'}")
        if hub is None:
            print(f"No devices configured. Add [[device]] tables to {CONFIG_FILE}")
            return 0
        for d in hub.devices:
            print(f"  {d.name}" + ("  (asks for confirmation)" if d.confirm else ""))
            for a in d.actions.values():
                print(f"      {a.name:12} -> event {a.event}" + (f"  (value: {a.value})" if a.value else ""))
            if d.camera is not None:
                kinds = " and ".join(k for k in ("snapshot", "stream") if getattr(d.camera, k))
                print(f"      camera       -> {kinds} (shown on the status display)")
        return 0
    # test DEVICE ACTION [VALUE]: fire it directly, without Claude or confirmation
    if hub is None:
        print(f"No devices configured. Add [[device]] tables to {CONFIG_FILE}")
        return 1
    if len(args.terms) < 2:
        print('Usage: computer ifttt test "<device>" <action> [value]')
        return 2
    name = " ".join(args.terms[0].lower().split())
    text, is_error = hub.trigger(name, args.terms[1].lower(), " ".join(args.terms[2:]))
    print(text)
    return 1 if is_error else 0


def devices(_: argparse.Namespace) -> int:
    """`computer devices`: list audio devices, for input_device / output_device."""
    import sounddevice as sd

    print(sd.query_devices())
    print("\nSet input_device / output_device in", CONFIG_FILE, "to a name or index.")
    return 0


def main() -> None:
    """Entry point for the `computer` command: parse arguments and run a subcommand."""
    p = argparse.ArgumentParser(prog="computer", description="Claude-powered, always-listening voice assistant.")
    sub = p.add_subparsers(dest="cmd")

    r = sub.add_parser("run", help="Start listening for \"Computer, ...\" (default)")
    r.add_argument("--no-web", action="store_true", help="Disable web search")
    r.add_argument("--persona", choices=["officer", "computer"], help="Override the configured persona")
    r.add_argument("--no-display", action="store_true", help="Do not start the status display")
    r.add_argument("--no-browser", action="store_true", help="Serve the status display but do not open a browser")
    r.set_defaults(func=run)

    link = sub.add_parser("link", help="Link a Claude account")
    link.add_argument("--api-key", action="store_true",
                      help="Store an API key in the system keychain instead of browser sign-in")
    link.add_argument("--file", action="store_true",
                      help="With --api-key: store the key in a private file (for background services)")
    link.set_defaults(func=lambda a: auth.link_with_api_key(a.file) if a.api_key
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

    dd = sub.add_parser("display", help="Preview the status display with simulated activity")
    dd.add_argument("--port", type=int, help="Port to serve on")
    dd.add_argument("--no-browser", action="store_true", help="Do not open a browser")
    dd.set_defaults(func=display_demo)

    it = sub.add_parser("ifttt", help="Set up and test smart-home devices (IFTTT Webhooks)")
    it.add_argument("action", nargs="?", default="list", choices=["link", "unlink", "list", "test"])
    it.add_argument("terms", nargs="*", help='for test: "<device>" <action> [value]')
    it.add_argument("--file", action="store_true",
                    help="With link: store the key in a private file (for background services)")
    it.set_defaults(func=ifttt_cmd)

    sub.add_parser("devices", help="List audio devices").set_defaults(func=devices)

    args = p.parse_args()
    if not args.cmd:  # plain `computer` (or `computer --no-web`) means `computer run`
        args = p.parse_args(["run", *sys.argv[1:]])
    sys.exit(args.func(args))
