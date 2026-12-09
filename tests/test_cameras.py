"""Cameras on the status display: config, the show_camera tool, and the guarded proxy.

A fake camera runs on this machine; nothing goes to the network.
"""

import base64
import threading
import time
import tomllib
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from ship_computer.brain import Brain
from ship_computer.cameras import Camera, fetch_snapshot
from ship_computer.config import Settings
from ship_computer.devices import DeviceHub, parse_devices
from ship_computer.display import DisplayServer, StatusBoard
from test_core import FakeClient, FakeStream
from test_memory import ToolStream

PNG = base64.b64decode(  # 1x1 transparent PNG
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII=")
FRAME = b"--frame\r\nContent-Type: image/png\r\n\r\n" + PNG + b"\r\n"


class FakeCamera(BaseHTTPRequestHandler):
    """/snap.png, /video.mjpg (endless MJPEG), /locked.png (basic auth user:pw)."""

    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path == "/locked.png" and self.headers.get("Authorization") != \
                "Basic " + base64.b64encode(b"user:p@ss").decode():
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="cam"')
            self.end_headers()
            return
        if self.path in ("/snap.png", "/locked.png"):
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(PNG)))
            self.end_headers()
            self.wfile.write(PNG)
        elif self.path == "/video.mjpg":
            self.send_response(200)
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
            self.end_headers()
            try:
                while True:
                    self.wfile.write(FRAME)
                    self.wfile.flush()
                    time.sleep(0.02)
            except OSError:
                pass
        else:
            self.send_error(404)


@pytest.fixture
def camera():
    server = ThreadingHTTPServer(("127.0.0.1", 0), FakeCamera)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()
    server.server_close()


def hub_for(base, timeout=120.0):
    config = f"""
[[device]]
name = "Front Door Camera"
camera = {{ snapshot = "{base}/snap.png", stream = "{base}/video.mjpg" }}

[[device]]
name = "garage"
actions = {{ open = "garage_open" }}
camera = {{ snapshot = "{base}/snap.png" }}
"""
    devices, problems = parse_devices(tomllib.loads(config)["device"])
    assert problems == []
    return DeviceHub(devices, key=lambda: "k", post=lambda u, p: (200, ""), camera_timeout=timeout)


# --- config and tool ------------------------------------------------------------

def test_camera_only_devices_and_bad_cameras():
    devices, problems = parse_devices([
        {"name": "porch cam", "camera": {"stream": "http://cam.local/video.mjpg"}},
        {"name": "bad scheme", "camera": {"snapshot": "rtsp://cam.local/live"}},
        {"name": "empty", "camera": {}},
        {"name": "not a table", "camera": "http://x/y.jpg"},
    ])
    assert [d.name for d in devices] == ["porch cam"]
    assert devices[0].slug == "porch-cam" and devices[0].actions == {}
    assert len(problems) == 4  # one each; "bad scheme" names the URL, then finds no address left


def test_show_camera_picks_the_source_and_expires():
    hub = hub_for("http://cam.local", timeout=90)
    hub.clock = lambda: 1000.0
    text, err, media = hub.run_camera_tool({"device": "front door camera", "mode": "live"})
    assert not err and "status display" in text
    assert media == {"device": "front door camera", "slug": "front-door-camera", "mode": "live",
                     "source": "stream", "refresh": 0, "t": 1000.0, "until": 1090.0}
    _, _, media = hub.run_camera_tool({"device": "front door camera", "mode": "still"})
    assert (media["source"], media["refresh"]) == ("snapshot", 10)
    _, _, media = hub.run_camera_tool({"device": "garage", "mode": "live"})  # no stream: fast stills
    assert (media["source"], media["refresh"]) == ("snapshot", 1)
    assert hub.run_camera_tool({"device": "garage", "mode": "off"}) == ("The camera is off the display.", False, None)
    text, err, _ = hub.run_camera_tool({"device": "kitchen", "mode": "live"})
    assert err and "Known cameras" in text
    assert hub.run_camera_tool({"device": "garage", "mode": "zoom"})[1]


def test_tools_and_prompt_cover_cameras():
    hub = hub_for("http://cam.local")
    assert [t["name"] for t in hub.tools()] == ["control_device", "show_camera"]
    assert hub.tool()["input_schema"]["properties"]["device"]["enum"] == ["garage"]  # only devices with actions
    assert hub.camera_tool()["input_schema"]["properties"]["device"]["enum"] == ["front door camera", "garage"]
    assert "Cameras:" in hub.prompt() and "never describe it" in hub.prompt()
    only_cams = DeviceHub([d for d in hub.devices if not d.actions])
    assert [t["name"] for t in only_cams.tools()] == ["show_camera"]
    assert "Devices:" not in only_cams.prompt()


def test_brain_puts_the_camera_on_the_board():
    hub = hub_for("http://cam.local")
    client = FakeClient([
        ToolStream("show_camera", {"device": "front door camera", "mode": "live"}),
        FakeStream(["The front door camera is on the display."]),
    ])
    brain = Brain(client, Settings(), devices=hub)
    seen = []
    brain.on_event = lambda kind, **d: seen.append((kind, d))
    assert brain.ask("show me the front door", lambda t: None) == "ok"
    assert [t["name"] for t in client.calls[0]["tools"]] == ["control_device", "show_camera", "web_search"]
    media = [d["media"] for k, d in seen if k == "media"]
    assert media and media[0]["slug"] == "front-door-camera"


# --- fetching and the display proxy ---------------------------------------------

def test_fetch_snapshot_with_credentials_in_the_url(camera):
    host = camera.removeprefix("http://")
    data, ctype = fetch_snapshot(f"http://user:p%40ss@{host}/locked.png")
    assert data == PNG and ctype == "image/png"
    with pytest.raises(OSError):
        fetch_snapshot(f"http://user:wrong@{host}/locked.png")


def test_display_serves_a_camera_only_while_it_is_shown(camera):
    hub = hub_for(camera, timeout=60)
    board = StatusBoard()
    server = DisplayServer(board, port=0).start()
    server.set_cameras(hub.cameras)
    snap = server.url + "camera/front-door-camera/snapshot"
    try:
        with pytest.raises(urllib.error.HTTPError) as e:  # nothing shown yet
            urllib.request.urlopen(snap, timeout=5)
        assert e.value.code == 404

        _, _, media = hub.run_camera_tool({"device": "front door camera", "mode": "still"})
        board.update(media=media)
        resp = urllib.request.urlopen(snap, timeout=5)
        assert resp.read() == PNG and resp.headers.get_content_type() == "image/png"

        with pytest.raises(urllib.error.HTTPError) as e:  # another camera: refused
            urllib.request.urlopen(server.url + "camera/garage/snapshot", timeout=5)
        assert e.value.code == 404

        board.update(media=dict(media, until=time.time() - 1))  # expired
        with pytest.raises(urllib.error.HTTPError):
            urllib.request.urlopen(snap, timeout=5)
    finally:
        server.stop()


def test_live_stream_passes_through_and_stops_when_hidden(camera):
    hub = hub_for(camera)
    board = StatusBoard()
    server = DisplayServer(board, port=0).start()
    server.set_cameras(hub.cameras)
    try:
        _, _, media = hub.run_camera_tool({"device": "front door camera", "mode": "live"})
        board.update(media=media)
        resp = urllib.request.urlopen(server.url + "camera/front-door-camera/stream", timeout=5)
        assert resp.headers["Content-Type"].startswith("multipart/x-mixed-replace")
        assert b"--frame" in resp.read(len(FRAME) * 2)
        board.update(media=None)  # taken off the display
        deadline = time.time() + 5
        while resp.read(65536) and time.time() < deadline:
            pass
        assert time.time() < deadline  # the server ended the stream
    finally:
        server.stop()


def test_bad_camera_reports_unavailable(camera):
    board = StatusBoard()
    server = DisplayServer(board, port=0).start()
    server.set_cameras({"x": Camera(snapshot=camera + "/video.mjpg")})  # not an image
    board.update(media={"slug": "x", "until": time.time() + 30})
    try:
        with pytest.raises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(server.url + "camera/x/snapshot", timeout=5)
        assert e.value.code == 502
    finally:
        server.stop()
