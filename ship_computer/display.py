"""Status display: a live, starship-console style status page.

The app keeps its state on a `StatusBoard`. A small web server on this machine
serves the page (`display.html`) and pushes each change to it with Server-Sent
Events. Open it in any browser, or full screen on a small display (kiosk mode).

Nothing is fetched from the internet. By default the server only listens on
127.0.0.1, so only this computer can see it.
"""

from __future__ import annotations

import copy
import json
import random
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources

from . import cameras as cams

LOG_LIMIT = 40  # event-log entries kept
TEXT_LIMIT = 4000  # characters kept of a growing field such as the response


class StatusBoard:
    """Thread-safe app state, with change notification for the display."""

    def __init__(self, **initial):
        # One condition guards the state and wakes /events streams on change.
        self._cond = threading.Condition()
        self._version = 0  # bumped on every change
        now = time.time()
        self._state: dict = {
            "state": "starting",  # starting | standby | listening | processing | speaking | alert | offline
            "state_since": now,
            "started": now,
            "wake_word": "computer",
            "heard": "",
            "request": "",
            "response": "",
            "level": 0.0,
            "persona": "",
            "voice": "",
            "model": "",
            "effort": "",
            "web_search": True,
            "exchanges": 0,
            "last_exchange": 0.0,
            "conversation_timeout": 300,
            "memory_enabled": False,
            "memory": {},
            "sleeping": False,
            "link": "unknown",  # unknown | online | offline | unauthorized
            "latency_ms": None,
            "last_error": "",
            "log": [],
            # The camera on screen, set by the show_camera tool, or None:
            # {device, slug, mode, source: "stream" | "snapshot", refresh, t, until}
            "media": None,
        }
        self._state.update(initial)

    # -- writing --

    def update(self, **fields) -> None:
        """Set fields; notify the display only if something actually changed."""
        with self._cond:
            if "state" in fields and fields["state"] != self._state.get("state"):
                fields.setdefault("state_since", time.time())
            changed = any(self._state.get(k) != v for k, v in fields.items())
            if changed:
                self._state.update(fields)
                self._bump()

    def append(self, field: str, text: str) -> None:
        """Add text to a field (the streamed response), keeping the last TEXT_LIMIT characters."""
        with self._cond:
            self._state[field] = (self._state.get(field, "") + text)[-TEXT_LIMIT:]
            self._bump()

    def log(self, message: str, kind: str = "info") -> None:
        """kind: info | memory | claude | alert"""
        with self._cond:
            # The code is decorative, like the numbers on a starship console.
            entry = {"t": time.time(), "kind": kind, "msg": message,
                     "code": f"{random.randint(10, 99)}-{random.randint(1000, 9999)}"}
            self._state["log"] = ([entry] + self._state["log"])[:LOG_LIMIT]
            self._bump()

    def _bump(self) -> None:
        self._version += 1
        self._cond.notify_all()

    # -- reading --

    def get(self, field: str):
        """One field's current value."""
        with self._cond:
            return self._state.get(field)

    def snapshot(self) -> tuple[int, dict]:
        """(version, a copy of the whole state)."""
        with self._cond:
            return self._version, copy.deepcopy(self._state)

    def wait(self, since: int, timeout: float) -> tuple[int, dict] | None:
        """Block until the state is newer than `since`; None on timeout."""
        with self._cond:
            if not self._cond.wait_for(lambda: self._version > since, timeout=timeout):
                return None
            return self._version, copy.deepcopy(self._state)


def _page() -> bytes:
    """display.html, read from the installed package."""
    return resources.files("ship_computer").joinpath("display.html").read_bytes()


class _Handler(BaseHTTPRequestHandler):
    """Serves the page (/), a JSON snapshot (/state), the live stream (/events)
    and, while one is on screen, a camera (/camera/<slug>/snapshot or /stream)
    or a web picture (/image/<id>)."""

    board: StatusBoard  # set on the subclass made by DisplayServer
    cameras: dict = {}  # slug -> Camera, replaced by DisplayServer.set_cameras
    images = None  # the images.ImageTool holding the current picture, set by set_images

    def log_message(self, *args) -> None:  # keep the console quiet
        pass

    def do_GET(self) -> None:
        if self.path in ("/", "/index.html"):
            body = _page()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/state":
            body = json.dumps(self.board.snapshot()[1]).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/events":
            self._stream()
        elif self.path.startswith("/camera/"):
            self._camera(self.path.split("?", 1)[0].split("/")[2:])
        elif self.path.startswith("/image/"):
            self._image(self.path.split("?", 1)[0][len("/image/"):])
        else:
            self.send_error(404)

    # -- cameras --

    def _showing(self, slug: str) -> bool:
        """Is this camera on the display right now? Feeds are served only then."""
        media = self.board.get("media")
        return bool(media) and media.get("slug") == slug and time.time() < media.get("until", 0)

    def _camera(self, parts: list[str]) -> None:
        if len(parts) != 2 or parts[1] not in ("snapshot", "stream"):
            self.send_error(404)
            return
        slug, kind = parts
        cam = self.cameras.get(slug)
        url = getattr(cam, kind, "") if cam else ""
        if not url or not self._showing(slug):
            self.send_error(404)  # never act as an open proxy to the cameras
            return
        try:
            if kind == "snapshot":
                data, ctype = cams.fetch_snapshot(url)
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(data)
                return
            upstream = cams.open_stream(url)
        except (OSError, ValueError) as e:
            self.send_error(502, f"Camera unavailable: {e}")
            return
        # MJPEG: pass the camera's bytes through until the camera leaves the
        # display, the camera stops, or the browser goes away.
        try:
            self.send_response(200)
            self.send_header("Content-Type", upstream.headers.get("Content-Type"))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            while self._showing(slug):
                chunk = upstream.read1(16384)
                if not chunk:
                    break
                self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass
        finally:
            upstream.close()

    # -- web pictures --

    def _image(self, image_id: str) -> None:
        """The picture from show_image, only while it is on screen."""
        media = self.board.get("media")
        found = self.images.image(image_id) if self.images is not None else None
        if (not found or not media or media.get("source") != "image" or media.get("id") != image_id
                or time.time() >= media.get("until", 0)):
            self.send_error(404)
            return
        data, ctype = found
        self.send_response(200)
        self.send_header("Content-Type", ctype)  # from the image's own signature
        self.send_header("Content-Length", str(len(data)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'none'")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _stream(self) -> None:
        """Server-Sent Events: send the state now, then again after every change."""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "keep-alive")
        self.end_headers()
        try:
            version, state = self.board.snapshot()
            self._send(state)
            while True:
                got = self.board.wait(version, timeout=15)
                if got is None:
                    # A comment line keeps proxies and browsers from closing an idle stream.
                    self.wfile.write(b": keep-alive\n\n")
                    self.wfile.flush()
                    continue
                version, state = got
                self._send(state)
                time.sleep(0.05)  # at most ~20 updates a second
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass  # the browser closed the page

    def _send(self, state: dict) -> None:
        """Send one SSE message. server_time lets the page correct for clock skew."""
        state["server_time"] = time.time()
        self.wfile.write(b"data: " + json.dumps(state).encode() + b"\n\n")
        self.wfile.flush()


class DisplayServer:
    """The status display's web server, running on a background thread."""

    def __init__(self, board: StatusBoard, host: str = "127.0.0.1", port: int = 8047):
        # A handler subclass bound to this board (http.server creates one handler per request).
        handler = type("Handler", (_Handler,), {"board": board})
        self.httpd = ThreadingHTTPServer((host, port), handler)
        self.httpd.daemon_threads = True  # open streams do not block shutdown
        # Print 127.0.0.1 rather than "localhost", which may resolve to IPv6 and fail.
        shown = "127.0.0.1" if host in ("127.0.0.1", "localhost", "0.0.0.0", "") else host
        self.url = f"http://{shown}:{self.httpd.server_port}/"
        self._handler = handler
        self._thread = threading.Thread(target=self.httpd.serve_forever, name="display", daemon=True)

    def set_cameras(self, cameras: dict) -> None:
        """Tell the server which cameras exist (slug -> cameras.Camera)."""
        self._handler.cameras = dict(cameras)

    def set_images(self, images) -> None:
        """Give the server the show_image tool, whose current picture it serves."""
        self._handler.images = images

    def start(self) -> "DisplayServer":
        self._thread.start()
        return self

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


# ------------------------------------------------------------------ demo --

# Scripted (request, reply) pairs for `computer display`.
_DEMO = [
    ("what is the population of mars",
     "Mars has no permanent population. Seven robotic missions are currently active there, "
     "including two rovers. I find the human urge to send machines ahead of themselves intriguing."),
    ("remember that my sister ana lives in lisbon",
     "Understood. I will remember that your sister Ana lives in Lisbon."),
    ("how long would it take to walk to the moon",
     "At five kilometers per hour without rest, approximately eight years and nine months. "
     "I do not recommend the attempt."),
    ("turn off the lights",
     "I am unable to control the lights. I have no connection to your home systems."),
]


def run_demo(board: StatusBoard, stop: threading.Event) -> None:
    """Cycle the board through simulated activity, for previewing the display."""
    board.update(state="standby", link="online", memory_enabled=True,
                 memory={"episodes": 42, "unconsolidated": 0, "semantic": 17, "procedural": 4, "synapses": 23})
    board.log("Systems online. Memory bank loaded: 21 memories.", "info")
    rng = random.Random(1701)
    i = 0

    def idle(seconds: float, level: float = 0.15) -> bool:
        """Wait, wiggling the mic meter around `level`. False if asked to stop."""
        end = time.time() + seconds
        while time.time() < end:
            board.update(level=max(0.0, min(1.0, rng.gauss(level, 0.06))))
            if stop.wait(0.1):
                return False
        return True

    while not stop.is_set():
        request, reply = _DEMO[i % len(_DEMO)]
        i += 1
        if not idle(3.0):
            return
        board.update(state="listening", heard="computer", request="", response="")
        board.log("Wake word detected.", "info")
        words = request.split()
        for n in range(1, len(words) + 1):
            board.update(heard="computer " + " ".join(words[:n]))
            if not idle(0.22, 0.6):
                return
        board.update(state="processing", request=request, heard="", level=0.0)
        mem = board.get("memory")
        board.log(f"Recalled {rng.randint(1, 4)} memories.", "memory")
        if not idle(1.2, 0.05):
            return
        board.update(latency_ms=rng.randint(650, 1400))
        board.update(state="speaking")
        for word in reply.split(" "):
            board.append("response", word + " ")
            if not idle(0.09, 0.0):
                return
        if request.startswith("remember"):
            mem = dict(mem, semantic=mem["semantic"] + 1)
            board.log("Stored memory #" + str(mem["semantic"] + mem["procedural"]) + ".", "memory")
        mem = dict(mem, episodes=mem["episodes"] + 1, unconsolidated=mem["unconsolidated"] + 1)
        board.update(memory=mem, exchanges=board.get("exchanges") + 1, last_exchange=time.time())
        board.log("Exchange complete.", "claude")
        if not idle(1.5, 0.0):
            return
        board.update(state="standby")
        if i % 4 == 0:
            board.update(state="alert", last_error="Network unreachable (simulated)")
            board.log("Unable to reach the network (simulated).", "alert")
            if not idle(2.5, 0.0):
                return
            board.update(state="standby", last_error="")
            board.update(sleeping=True)
            board.log("Sleep cycle: consolidating memories.", "memory")
            if not idle(3.0):
                return
            mem = board.get("memory")
            board.update(sleeping=False, memory=dict(mem, unconsolidated=0, semantic=mem["semantic"] + 1,
                                                     synapses=mem["synapses"] + 2))
            board.log("Sleep cycle complete: 1 memory formed.", "memory")
