"""Fetching camera images for the status display.

IFTTT Webhooks only sends commands; it cannot return a picture or a video
feed. So each camera is reached directly at the addresses it (or a hub such as
Home Assistant, Frigate, go2rtc or Blue Iris) provides:

* snapshot: an http(s) URL that returns one JPEG/PNG image
* stream:   an http(s) URL that returns an MJPEG stream
            (multipart/x-mixed-replace), which browsers show in an <img>

RTSP and HLS are not shown directly; a hub such as go2rtc can turn them into
MJPEG. Credentials may be written in the URL (http://user:pass@host/...);
basic and digest authentication are both handled. The display server fetches
the images itself, so camera addresses and passwords never reach the browser.
"""

from __future__ import annotations

import urllib.parse
import urllib.request
from dataclasses import dataclass

TIMEOUT = 10.0  # seconds to wait for a camera
MAX_SNAPSHOT = 15 * 1024 * 1024  # bytes; a sane upper bound for one image


@dataclass(frozen=True)
class Camera:
    snapshot: str = ""  # URL of a single image
    stream: str = ""  # URL of an MJPEG stream


def valid_url(url: str) -> bool:
    """True for an absolute http(s) URL with a host."""
    try:
        p = urllib.parse.urlsplit(url)
    except ValueError:
        return False
    return p.scheme in ("http", "https") and bool(p.hostname)


def _open(url: str, timeout: float = TIMEOUT):
    """Open a camera URL, moving any user:pass@ in it into basic/digest auth."""
    p = urllib.parse.urlsplit(url)
    handlers = []
    if p.username is not None:
        host = p.hostname + (f":{p.port}" if p.port else "")
        url = urllib.parse.urlunsplit((p.scheme, host, p.path, p.query, p.fragment))
        passwords = urllib.request.HTTPPasswordMgrWithDefaultRealm()
        passwords.add_password(None, url, urllib.parse.unquote(p.username),
                               urllib.parse.unquote(p.password or ""))
        handlers += [urllib.request.HTTPBasicAuthHandler(passwords),
                     urllib.request.HTTPDigestAuthHandler(passwords)]
    opener = urllib.request.build_opener(*handlers)
    req = urllib.request.Request(url, headers={"User-Agent": "ship-computer"})
    return opener.open(req, timeout=timeout)


def fetch_snapshot(url: str) -> tuple[bytes, str]:
    """One image: (bytes, content type). Raises OSError/ValueError on failure."""
    with _open(url) as resp:
        ctype = resp.headers.get_content_type()
        if not ctype.startswith("image/"):
            raise ValueError(f"camera returned {ctype}, not an image")
        data = resp.read(MAX_SNAPSHOT + 1)
        if len(data) > MAX_SNAPSHOT:
            raise ValueError("image too large")
        return data, ctype


def open_stream(url: str):
    """Open an MJPEG stream. Returns the response; read it in chunks and close it."""
    resp = _open(url)
    ctype = resp.headers.get("Content-Type", "")
    if not ctype.lower().startswith("multipart/"):
        resp.close()
        raise ValueError(f"camera returned {ctype or 'no content type'}, not an MJPEG stream")
    return resp
