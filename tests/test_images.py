"""Web pictures on the status display: the guarded fetch, the show_image tool and the display route.

A fake web server runs on this machine; nothing goes to the network. Because
it is on 127.0.0.1, tests that fetch from it switch the public-address guard
off, and one test checks that the guard blocks it.
"""

import base64
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from ship_computer import images
from ship_computer.brain import Brain
from ship_computer.config import Settings
from ship_computer.display import DisplayServer, StatusBoard
from ship_computer.images import BlockedAddress, ImageTool, check_url, fetch_image, sniff
from test_core import FakeClient, FakeStream
from test_memory import ToolStream

PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII=")
PNG += b"\0" * 200  # padded past the "too small to be a picture" limit
PAGE = b"""<!doctype html><html><head><title>Andromeda</title>
<meta property="og:title" content="Andromeda Galaxy">
<meta property="og:image" content="/media/andromeda.png">
</head><body>Article</body></html>"""


class FakeWeb(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, ctype, body, code=200):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        routes = {
            "/media/andromeda.png": ("image/png", PNG),
            "/mislabelled": ("application/octet-stream", PNG),
            "/wiki/Andromeda": ("text/html; charset=utf-8", PAGE),
            "/plain-page": ("text/html", b"<html><body>No picture here</body></html>"),
            "/fake.png": ("image/png", b"<script>alert(1)</script>" * 20),
            "/vector.svg": ("image/svg+xml", b"<svg xmlns='http://www.w3.org/2000/svg'></svg>" * 5),
        }
        if self.path in routes:
            self._send(*routes[self.path])
        elif self.path == "/moved":
            self.send_response(302)
            self.send_header("Location", "/media/andromeda.png")
            self.end_headers()
        elif self.path == "/to-file":
            self.send_response(302)
            self.send_header("Location", "file:///etc/passwd")
            self.end_headers()
        else:
            self.send_error(404)


@pytest.fixture
def web():
    server = ThreadingHTTPServer(("127.0.0.1", 0), FakeWeb)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()
    server.server_close()


@pytest.fixture
def allow_local(monkeypatch):
    monkeypatch.setattr(images, "_public", lambda address: True)


# --- the guarded fetch -----------------------------------------------------------

def test_sniff_and_check_url():
    assert sniff(PNG) == "image/png"
    assert sniff(b"\xff\xd8\xff\xe0rest") == "image/jpeg"
    assert sniff(b"RIFF\0\0\0\0WEBPVP8 ") == "image/webp"
    assert sniff(b"<svg") is None and sniff(b"<html>") is None
    assert check_url(" https://example.org/a.png ") == "https://example.org/a.png"
    for bad in ("ftp://example.org/a.png", "file:///etc/passwd", "javascript:alert(1)",
                "https://user:pw@example.org/a.png", "example.org/a.png", 42, None):
        with pytest.raises(ValueError):
            check_url(bad)


def test_private_addresses_are_refused(web):
    assert not images._public("127.0.0.1") and not images._public("192.168.1.10")
    assert not images._public("10.0.0.1") and not images._public("169.254.169.254")
    assert not images._public("::1") and not images._public("::ffff:192.168.1.1")
    assert images._public("93.184.215.14")
    with pytest.raises(BlockedAddress):  # the fake server is on this machine
        fetch_image(web + "/media/andromeda.png")


def test_fetch_an_image_or_a_pages_main_picture(web, allow_local):
    assert fetch_image(web + "/media/andromeda.png") == (PNG, "image/png", web + "/media/andromeda.png")
    data, ctype, source = fetch_image(web + "/wiki/Andromeda")  # og:image, a relative address
    assert data == PNG and source == web + "/media/andromeda.png"
    assert fetch_image(web + "/mislabelled")[1] == "image/png"  # the bytes decide, not the header
    assert fetch_image(web + "/moved")[0] == PNG  # a redirect to a public image is fine


@pytest.mark.parametrize("path", ["/plain-page", "/fake.png", "/vector.svg"])
def test_things_that_are_not_pictures_are_refused(web, allow_local, path):
    with pytest.raises(ValueError):
        fetch_image(web + path)


def test_redirects_to_other_schemes_and_missing_pages_fail(web, allow_local):
    with pytest.raises(OSError):
        fetch_image(web + "/to-file")
    with pytest.raises(urllib.error.HTTPError):
        fetch_image(web + "/nowhere.png")


def test_large_images_are_refused(web, allow_local, monkeypatch):
    monkeypatch.setattr(images, "MAX_IMAGE", 100)
    with pytest.raises(ValueError, match="larger"):
        fetch_image(web + "/media/andromeda.png")


# --- the tool --------------------------------------------------------------------

def fake_fetch(url):
    if url == "https://example.org/wiki/Andromeda":
        return PNG, "image/png", "https://upload.www.example.org/andromeda.png"
    if url == "https://192.168.1.1/":
        raise BlockedAddress("not public")
    raise ValueError("the page has no main picture; pass the address of an image instead")


def test_show_image_tool_shows_and_clears():
    tool = ImageTool(timeout=90, fetch=fake_fetch, clock=lambda: 1000.0)
    assert tool.tool()["name"] == "show_image" and "show_image" in tool.prompt()
    text, err, media = tool.run({"action": "show", "url": "https://example.org/wiki/Andromeda",
                                 "caption": "  Andromeda   galaxy "})
    assert not err and "upload.www.example.org" in text
    assert media["device"] == "Andromeda galaxy" and media["source"] == "image"
    assert media["host"] == "upload.www.example.org" and media["until"] == 1090.0
    assert tool.image(media["id"]) == (PNG, "image/png") and tool.image("other") is None

    text, err, media2 = tool.run({"action": "show", "url": "https://example.org/nothing"})
    assert err and "no main picture" in text and media2 is None
    assert tool.image(media["id"])  # a failed attempt leaves the current picture alone
    assert tool.run({"action": "show", "url": "https://192.168.1.1/"})[0].startswith("Not shown: that address")

    assert tool.run({"action": "clear"}) == ("The display is clear.", False, None)
    assert tool.image(media["id"]) is None
    assert tool.run({"action": "zoom"})[1] and tool.run("show")[1]


def test_brain_offers_show_image_and_puts_it_on_the_board():
    tool = ImageTool(fetch=fake_fetch)
    client = FakeClient([
        ToolStream("show_image", {"action": "show", "url": "https://example.org/wiki/Andromeda",
                                  "caption": "Andromeda galaxy"}),
        FakeStream(["A picture of the Andromeda galaxy from example.org is on the display."]),
    ])
    brain = Brain(client, Settings(), images=tool)
    seen = []
    brain.on_event = lambda kind, **d: seen.append((kind, d))
    assert brain.ask("show me a picture of the Andromeda galaxy", lambda t: None) == "ok"
    assert [t["name"] for t in client.calls[0]["tools"]] == ["show_image", "web_search"]
    assert "Images:" in client.calls[0]["system"][0]["text"]
    media = [d["media"] for k, d in seen if k == "media"]
    assert media and media[0]["device"] == "Andromeda galaxy"
    assert "show_image" not in [t["name"] for t in Brain(FakeClient([]), Settings()).tools]


# --- the display route -----------------------------------------------------------

def test_display_serves_the_picture_only_while_it_is_shown():
    tool = ImageTool(timeout=60, fetch=fake_fetch)
    board = StatusBoard()
    server = DisplayServer(board, port=0).start()
    server.set_images(tool)
    try:
        _, _, media = tool.run({"action": "show", "url": "https://example.org/wiki/Andromeda"})
        url = server.url + "image/" + media["id"]
        with pytest.raises(urllib.error.HTTPError) as e:  # stored, but not on the board yet
            urllib.request.urlopen(url, timeout=5)
        assert e.value.code == 404

        board.update(media=media)
        resp = urllib.request.urlopen(url, timeout=5)
        assert resp.read() == PNG and resp.headers.get_content_type() == "image/png"
        assert resp.headers["X-Content-Type-Options"] == "nosniff"

        with pytest.raises(urllib.error.HTTPError):  # a guessed id
            urllib.request.urlopen(server.url + "image/1-0", timeout=5)
        board.update(media=dict(media, until=time.time() - 1))  # expired
        with pytest.raises(urllib.error.HTTPError):
            urllib.request.urlopen(url, timeout=5)
    finally:
        server.stop()
