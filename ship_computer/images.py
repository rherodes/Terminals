"""Pictures from the web on the status display: the `show_image` tool.

Claude cannot draw, so a requested picture is one found on the web. Claude
finds it with web search and passes either the address of an image, or of a
page about the subject; for a page, its main picture is used (the og:image or
twitter:image that sites declare for link previews, which encyclopedia
articles and news pages nearly always have).

The fetch is guarded, because the address comes from web content:

* http(s) only, no passwords in the address, at most 3 redirects, no proxy
* every connection must reach a public internet address, checked on the
  socket itself, so the computer cannot be pointed at your router, your
  cameras or anything else on your home network (redirects included)
* the bytes must really be a JPEG, PNG, GIF or WebP image (checked by their
  signature, not by what the server claims), up to 10 MB; SVG is refused

The picture is kept in memory (only the latest one) and served by the status
display only while it is on screen, under an id that changes every time.
"""

from __future__ import annotations

import http.client
import ipaddress
import itertools
import threading
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from html.parser import HTMLParser

TIMEOUT = 10.0  # seconds to wait for a web server
MAX_IMAGE = 10 * 1024 * 1024  # bytes
MAX_PAGE = 2 * 1024 * 1024  # bytes of a page read while looking for its picture
MAX_CAPTION = 80  # characters
USER_AGENT = "ship-computer/1.0 (home voice assistant; shows one picture on its own display)"

# Leading bytes of each accepted image type.
_SIGNATURES = [
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
]


def sniff(data: bytes) -> str | None:
    """The image type of `data` from its signature, or None if not an accepted image."""
    for magic, ctype in _SIGNATURES:
        if data.startswith(magic):
            return ctype
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


# -- the network guard --

def _public(address: str) -> bool:
    """True for an address on the public internet (not private, loopback, link-local...)."""
    ip = ipaddress.ip_address(address.split("%", 1)[0])
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_global


class BlockedAddress(OSError):
    """The server is not on the public internet."""


def _check_peer(sock) -> None:
    host = sock.getpeername()[0]
    if not _public(host):
        sock.close()
        raise BlockedAddress(f"{host} is not a public internet address")


class _GuardedHTTP(http.client.HTTPConnection):
    def connect(self):
        super().connect()
        _check_peer(self.sock)  # checked on the real connection, so DNS tricks do not help


class _GuardedHTTPS(http.client.HTTPSConnection):
    def connect(self):
        super().connect()
        _check_peer(self.sock)  # before any request is sent


class _HTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(_GuardedHTTP, req)


class _HTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_GuardedHTTPS, req, context=self._context)


class _Redirects(urllib.request.HTTPRedirectHandler):
    max_redirections = 3


def _opener() -> urllib.request.OpenerDirector:
    """http and https only (no file:, ftp: or data:), no proxy, guarded connections."""
    opener = urllib.request.OpenerDirector()
    for handler in (_HTTPHandler(), _HTTPSHandler(), _Redirects(),
                    urllib.request.HTTPErrorProcessor(), urllib.request.HTTPDefaultErrorHandler(),
                    urllib.request.UnknownHandler()):
        opener.add_handler(handler)
    return opener


def check_url(url: object) -> str:
    """The url if it is an http(s) address without credentials; else ValueError."""
    if not isinstance(url, str) or len(url) > 2000:
        raise ValueError("the address must be a web address")
    try:
        p = urllib.parse.urlsplit(url.strip())
    except ValueError:
        raise ValueError("the address is not valid") from None
    if p.scheme not in ("http", "https") or not p.hostname:
        raise ValueError("the address must start with http:// or https://")
    if p.username is not None or p.password is not None:
        raise ValueError("addresses with passwords are not allowed")
    return url.strip()


# -- finding a page's main picture --

class _PictureFinder(HTMLParser):
    """Collects the picture a page declares for link previews."""

    KEYS = ("og:image:secure_url", "og:image:url", "og:image", "twitter:image", "twitter:image:src")

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.found: dict[str, str] = {}

    def handle_starttag(self, tag, attrs):
        a = {k.lower(): (v or "") for k, v in attrs}
        if tag == "meta":
            key = (a.get("property") or a.get("name") or "").strip().lower()
            if key in self.KEYS and a.get("content", "").strip():
                self.found.setdefault(key, a["content"].strip())
        elif tag == "link" and "image_src" in a.get("rel", "").lower().split() and a.get("href", "").strip():
            self.found.setdefault("image_src", a["href"].strip())

    def best(self) -> str | None:
        for key in (*self.KEYS, "image_src"):
            if key in self.found:
                return self.found[key]
        return None


def _page_picture(html: bytes, base: str) -> str | None:
    finder = _PictureFinder()
    try:
        finder.feed(html.decode("utf-8", "replace"))
    except Exception:  # a broken page simply has no usable picture
        return None
    found = finder.best()
    return urllib.parse.urljoin(base, found) if found else None


# -- fetching --

def _get(url: str, opener, limit: int):
    """(bytes up to limit+1, header content type, final url)."""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "image/*,text/html;q=0.8"})
    try:
        resp = opener.open(req, timeout=TIMEOUT)
    except urllib.error.URLError as e:
        if isinstance(e.reason, BlockedAddress):
            raise e.reason from None  # say plainly why, rather than as a network error
        raise
    with resp:
        return resp.read(limit + 1), resp.headers.get_content_type(), resp.geturl()


def fetch_image(url: str, opener=None) -> tuple[bytes, str, str]:
    """Fetch a picture from an image address, or the main picture of a page.

    Returns (bytes, content type, address of the image). Raises OSError when a
    server cannot be reached or is not public, ValueError when no image is there.
    """
    url = check_url(url)
    opener = opener or _opener()
    data, ctype, final = _get(url, opener, MAX_IMAGE)
    if ctype in ("text/html", "application/xhtml+xml"):
        picture = _page_picture(data[:MAX_PAGE], final)
        if not picture:
            raise ValueError("the page has no main picture; pass the address of an image instead")
        url = check_url(picture)
        data, ctype, final = _get(url, opener, MAX_IMAGE)
    if len(data) > MAX_IMAGE:
        raise ValueError("the image is larger than 10 MB")
    kind = sniff(data)
    if kind is None:
        raise ValueError(f"the address returned {ctype}, not a JPEG, PNG, GIF or WebP image")
    if len(data) < 100:
        raise ValueError("the image is too small to be a real picture")
    return data, kind, final


# -- the tool --

class ImageTool:
    """The `show_image` tool: one web picture at a time on the status display."""

    def __init__(self, timeout: float = 120.0, fetch: Callable = fetch_image, clock: Callable[[], float] | None = None):
        import time

        self.timeout = timeout
        self.fetch = fetch
        self.clock = clock or time.time
        self._lock = threading.Lock()
        self._ids = itertools.count(1)
        self._current: tuple[str, bytes, str] | None = None  # (id, bytes, content type)

    def image(self, image_id: str) -> tuple[bytes, str] | None:
        """The stored picture with this id, for the display server, or None."""
        with self._lock:
            if self._current and self._current[0] == image_id:
                return self._current[1], self._current[2]
        return None

    def tool(self) -> dict:
        return {
            "name": "show_image",
            "description": (
                "Show a picture from the web on the status display, or clear the display. "
                "Find the picture with web search first. Pass the address of an image file, or of a page "
                "about the subject (such as an encyclopedia article), whose main picture is then shown. "
                "You cannot see the picture yourself."
            ),
            "eager_input_streaming": True,
            "input_schema": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["show", "clear"],
                               "description": "show = put the picture up; clear = take whatever is on the "
                                              "display off."},
                    "url": {"type": "string", "description": "http(s) address of the image or page (for show)."},
                    "caption": {"type": "string",
                                "description": "A few words naming what was asked for, e.g. 'Andromeda galaxy'."},
                },
                "required": ["action"],
                "additionalProperties": False,
            },
        }

    def prompt(self) -> str:
        return (
            "Images: with the show_image tool you can put one picture from the web on the status display when "
            "the crew member asks to see a picture of something. First find a source with web search; an "
            "encyclopedia article or an official page about the subject usually works best. If the tool reports "
            "an error, you may try one other source. You cannot see the picture, so never describe what is in "
            "it; say in one short sentence that it is on the display and which site it came from. Never claim "
            "you made it. Do not show sexual, gory or hateful images, or pictures of private individuals. A "
            "picture leaves the display by itself after a few minutes, or when asked, with action clear."
        )

    def run(self, data: object) -> tuple[str, bool, dict | None]:
        """Run one show_image call. Returns (result text, is_error, display media or None)."""
        if not isinstance(data, dict):
            return "Invalid input: input must be an object", True, None
        action = data.get("action")
        if action == "clear":
            with self._lock:
                self._current = None
            return "The display is clear.", False, None
        if action != "show":
            return "Invalid input: action must be show or clear", True, None
        caption = data.get("caption", "")
        if not isinstance(caption, str):
            return "Invalid input: caption must be a string", True, None
        caption = " ".join(caption.split())[:MAX_CAPTION] or "Image"
        try:
            image, ctype, source = self.fetch(data.get("url"))
        except BlockedAddress:
            return "Not shown: that address is not on the public internet.", True, None
        except ValueError as e:
            return f"Not shown: {e}.", True, None
        except OSError as e:
            reason = getattr(e, "reason", None) or getattr(e, "code", None) or e
            return f"Not shown: the image could not be fetched ({reason}).", True, None
        host = (urllib.parse.urlsplit(source).hostname or "").removeprefix("www.")
        image_id = f"{next(self._ids)}-{int(self.clock() * 1000) % 100000}"
        with self._lock:
            self._current = (image_id, image, ctype)
        now = self.clock()
        media = {"device": caption, "slug": "", "mode": "image", "source": "image", "id": image_id,
                 "host": host, "refresh": 0, "t": now, "until": now + self.timeout}
        return (f"Showing the picture from {host} on the status display for the next "
                f"{int(self.timeout // 60) or 1} minutes. You cannot see it yourself."), False, media
