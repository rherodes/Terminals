"""Settings, file locations and the optional config.toml."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field, fields
from pathlib import Path

from platformdirs import user_config_dir, user_data_dir

APP_NAME = "ship-computer"
# Per-user folders chosen by platformdirs, e.g. on Linux:
#   CONFIG_DIR = ~/.config/ship-computer        (config.toml, api-key)
#   DATA_DIR   = ~/.local/share/ship-computer   (speech model, voices, memory.db)
CONFIG_DIR = Path(user_config_dir(APP_NAME))
DATA_DIR = Path(user_data_dir(APP_NAME))
CONFIG_FILE = CONFIG_DIR / "config.toml"


@dataclass
class Settings:
    """Every setting, with its default. Any field can be set in config.toml."""

    # Wake word. Requests must begin with this word.
    wake_word: str = "computer"
    # Seconds to wait for a request after a bare "Computer".
    follow_up_seconds: float = 8.0

    # Personality: "officer" (see the Persona Bible) or "computer" (terse ship computer)
    persona: str = "officer"
    user_name: str = ""  # optional; the officer addresses you by name, sparingly

    # Claude
    model: str = "claude-opus-5-5"
    # Spoken answers are short and latency matters, so effort defaults to low.
    effort: str = "low"
    max_tokens: int = 8000
    web_search: bool = True
    # Start a fresh conversation after this many idle seconds.
    conversation_timeout: float = 300.0
    # Start a fresh conversation after this many exchanges.
    max_exchanges: int = 30
    location: str = ""  # optional, e.g. "Seattle, WA" - helps with weather/local questions

    # Memory bank (a local SQLite database, see memory.py). Empty path = default location.
    memory: bool = True
    memory_path: str = ""

    # Status display (a local web page). Use display_host = "0.0.0.0" to view it
    # from another device on your network; it shows your requests, so take care.
    display: bool = True
    display_host: str = "127.0.0.1"
    display_port: int = 8047
    display_open_browser: bool = True

    # Speech recognition (Vosk, runs offline)
    vosk_model: str = "vosk-model-small-en-us-0.15"
    input_device: str = ""  # sounddevice name or index; empty = system default

    # Voice (Piper, runs offline) + effects
    # "officer" or "ship"; empty = match the persona (officer -> officer, computer -> ship)
    voice_style: str = ""
    voice: str = ""  # a Piper voice name; empty = the style's voice
    speaking_rate: float = 0.0  # 0 = the style's rate; <1 slower, >1 faster
    voice_pitch: float = 0.0  # semitones added to the style's pitch; e.g. -1 to undo the officer's lift
    voice_effects: bool = True
    output_device: str = ""
    chirps: bool = True

    # Smart-home devices controlled through IFTTT Webhooks: one [[device]] table
    # each in config.toml (see devices.py). Empty = no device control.
    device: list = field(default_factory=list)
    # Seconds a camera stays on the status display after it is asked for.
    camera_timeout: float = 120.0
    # show_image: pictures from the web on the status display (needs the display).
    show_images: bool = True
    image_timeout: float = 120.0  # seconds a picture stays on the display


def load_settings(path: Path = CONFIG_FILE) -> Settings:
    """Defaults, overridden by config.toml if it exists. Unknown keys are reported and ignored."""
    settings = Settings()
    if path.exists():
        with path.open("rb") as f:
            data = tomllib.load(f)
        known = {f.name for f in fields(Settings)}
        for key, value in data.items():
            if key in known:
                setattr(settings, key, value)
            else:
                print(f"[config] Ignoring unknown setting '{key}' in {path}")
    return settings


def memory_path(settings: Settings) -> Path:
    """Where the memory bank lives: the configured path, else DATA_DIR/memory.db."""
    return Path(settings.memory_path).expanduser() if settings.memory_path else DATA_DIR / "memory.db"


def device_arg(value: str) -> int | str | None:
    """Turn a configured device into what sounddevice expects."""
    if not value:
        return None  # None = the system default device
    # "2" means device index 2; anything else is matched against device names.
    return int(value) if value.isdigit() else value
