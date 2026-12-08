"""Status display: board state, the web server and its live event stream."""

import json
import threading
import urllib.request

from ship_computer.display import DisplayServer, StatusBoard, run_demo
from ship_computer.listener import WakeWordParser, mic_level


def test_board_updates_versions_and_logs():
    b = StatusBoard(persona="officer")
    v0, s0 = b.snapshot()
    assert s0["state"] == "starting" and s0["persona"] == "officer"
    b.update(state="standby")
    b.update(state="standby")  # no change, no new version
    v1, s1 = b.snapshot()
    assert v1 == v0 + 1 and s1["state_since"] >= s0["state_since"]
    b.append("response", "Hello. ")
    b.append("response", "World.")
    b.log("Systems online.")
    _, s = b.snapshot()
    assert s["response"] == "Hello. World." and s["log"][0]["msg"] == "Systems online."
    assert b.wait(b.snapshot()[0], timeout=0.05) is None


def test_server_serves_page_state_and_events():
    board = StatusBoard()
    server = DisplayServer(board, port=0).start()
    try:
        page = urllib.request.urlopen(server.url, timeout=5).read().decode()
        assert "Ship Computer" in page and "EventSource" in page
        assert "fonts.googleapis" not in page  # nothing loaded from the internet
        state = json.loads(urllib.request.urlopen(server.url + "state", timeout=5).read())
        assert state["state"] == "starting"

        stream = urllib.request.urlopen(server.url + "events", timeout=5)
        first = json.loads(stream.readline().decode()[len("data: "):])
        stream.readline()
        assert first["state"] == "starting"
        threading.Timer(0.1, lambda: board.update(state="listening", heard="computer")).start()
        second = json.loads(stream.readline().decode()[len("data: "):])
        assert second["state"] == "listening" and second["heard"] == "computer"
        stream.close()
    finally:
        server.stop()
    assert server.url.startswith("http://127.0.0.1:")


def test_demo_runs_through_states():
    board = StatusBoard()
    stop = threading.Event()
    seen = set()
    t = threading.Thread(target=run_demo, args=(board, stop), daemon=True)
    t.start()
    version = 0
    for _ in range(400):
        got = board.wait(version, timeout=0.5)
        if got:
            version, s = got
            seen.add(s["state"])
        if {"standby", "listening", "processing", "speaking"} <= seen:
            break
    stop.set()
    t.join(timeout=2)
    assert {"standby", "listening", "processing", "speaking"} <= seen


def test_mic_level_and_wake_match():
    import numpy as np

    silence = np.zeros(1600, dtype=np.int16).tobytes()
    loud = (np.sin(np.arange(1600) / 5) * 20000).astype(np.int16).tobytes()
    assert mic_level(silence) == 0.0
    assert mic_level(loud) > 0.9
    p = WakeWordParser()
    assert p.matches("computer what time") and not p.matches("my computer")
