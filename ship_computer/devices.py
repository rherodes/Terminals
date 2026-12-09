"""Smart-home control through IFTTT Webhooks.

IFTTT (ifttt.com) connects to most smart-home brands. You make an applet for
each action, "If Webhooks receives event `lights_on`, then turn on the living
room lights", and list those events in config.toml:

    [[device]]
    name = "living room lights"
    actions = { on = "lights_on", off = "lights_off" }

    [[device]]
    name = "thermostat"
    actions = { set = { event = "thermostat_set", value = "temperature in degrees Fahrenheit" } }

    [[device]]
    name = "garage door"
    actions = { open = "garage_open", close = "garage_close" }
    confirm = true    # ask "Please confirm" before acting

Claude gets a `control_device` tool that can only fire the events listed here.
Triggering an event sends one HTTPS request to maker.ifttt.com with your
Webhooks key; an optional value goes along as `value1` for the applet to use.

IFTTT only reports that it received the event, not what the device did, so the
computer says it has sent the command rather than that the device has changed.

The key (from https://ifttt.com/maker_webhooks/settings, the part after
/use/) is stored like the Claude API key: in the system keychain, or a private
file. An IFTTT_KEY environment variable, if set, is used first.
"""

from __future__ import annotations

import getpass
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field

import keyring

from .config import CONFIG_DIR

KEYRING_SERVICE = "ship-computer"
KEYRING_USER = "ifttt-webhooks-key"
KEY_FILE = CONFIG_DIR / "ifttt-key"
TRIGGER_URL = "https://maker.ifttt.com/trigger/{event}/with/key/{key}"
TIMEOUT = 10.0  # seconds to wait for IFTTT

# IFTTT event names: letters, digits, underscores and hyphens.
_EVENT = re.compile(r"^[A-Za-z0-9_-]{1,100}$")


# ------------------------------------------------------------------ the key --


def stored_key() -> str | None:
    """The Webhooks key: IFTTT_KEY, then the keychain, then the key file."""
    if os.environ.get("IFTTT_KEY"):
        return os.environ["IFTTT_KEY"].strip()
    try:
        key = keyring.get_password(KEYRING_SERVICE, KEYRING_USER)
        if key:
            return key
    except Exception:  # no keychain backend
        pass
    try:
        return KEY_FILE.read_text().strip() or None
    except OSError:
        return None


def link_key(use_file: bool = False) -> int:
    """`computer ifttt link [--file]`: save the Webhooks key."""
    print("Find your key at https://ifttt.com/maker_webhooks/settings (the part after /use/).")
    key = getpass.getpass("Paste your IFTTT Webhooks key (input hidden): ").strip()
    if not key:
        print("No key entered; nothing changed.")
        return 1
    # Accept the whole URL too: https://maker.ifttt.com/use/<key>
    key = key.rstrip("/").rsplit("/", 1)[-1]
    if not use_file:
        try:
            keyring.set_password(KEYRING_SERVICE, KEYRING_USER, key)
            print("Key saved to the system keychain.")
            return 0
        except Exception as e:
            print(f"No usable system keychain ({type(e).__name__}).")
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    # Created 0600 from the start, so the key is never readable by other users.
    fd = os.open(KEY_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(key + "\n")
    os.chmod(KEY_FILE, 0o600)
    print(f"Key saved to {KEY_FILE} (readable only by you).")
    return 0


def unlink_key() -> int:
    """`computer ifttt unlink`: remove the saved Webhooks key."""
    removed = False
    try:
        keyring.delete_password(KEYRING_SERVICE, KEYRING_USER)
        removed = True
    except Exception:
        pass
    if KEY_FILE.exists():
        KEY_FILE.unlink()
        removed = True
    print("Removed the IFTTT key." if removed else "No saved IFTTT key to remove.")
    return 0


# ------------------------------------------------------------ configuration --


@dataclass(frozen=True)
class Action:
    name: str  # what the crew member says: "on", "off", "set"
    event: str  # the IFTTT Webhooks event it fires
    value: str = ""  # if set, the action takes a value; this describes it


@dataclass(frozen=True)
class Device:
    name: str
    actions: dict[str, Action]
    confirm: bool = False  # ask the crew member to confirm before acting


def parse_devices(entries: list) -> tuple[list[Device], list[str]]:
    """Read `[[device]]` tables from config.toml. Returns (devices, problems)."""
    devices: list[Device] = []
    problems: list[str] = []
    seen: set[str] = set()
    for i, entry in enumerate(entries or [], 1):
        where = f"[[device]] #{i}"
        if not isinstance(entry, dict):
            problems.append(f"{where}: not a table")
            continue
        name = " ".join(str(entry.get("name", "")).lower().split())
        if not name:
            problems.append(f"{where}: missing name")
            continue
        where = f"device '{name}'"
        if name in seen:
            problems.append(f"{where}: listed twice")
            continue
        raw = entry.get("actions")
        if not isinstance(raw, dict) or not raw:
            problems.append(f"{where}: needs actions, e.g. actions = {{ on = \"event_name\" }}")
            continue
        actions: dict[str, Action] = {}
        for action_name, spec in raw.items():
            action_name = " ".join(str(action_name).lower().split())
            if isinstance(spec, str):
                event, value = spec, ""
            elif isinstance(spec, dict):
                event, value = str(spec.get("event", "")), str(spec.get("value", ""))
            else:
                problems.append(f"{where}, action '{action_name}': must be an event name or a table")
                continue
            if not _EVENT.match(event):
                problems.append(f"{where}, action '{action_name}': '{event}' is not a valid IFTTT event name")
                continue
            actions[action_name] = Action(action_name, event, value)
        unknown = set(entry) - {"name", "actions", "confirm"}
        if unknown:
            problems.append(f"{where}: ignoring unknown keys {', '.join(sorted(unknown))}")
        if actions:
            seen.add(name)
            devices.append(Device(name, actions, bool(entry.get("confirm", False))))
    return devices, problems


# ------------------------------------------------------------------ sending --


def _post(url: str, payload: dict) -> tuple[int, str]:
    """POST JSON; return (HTTP status, body). Raises OSError if IFTTT is unreachable."""
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode(), method="POST",
        headers={"Content-Type": "application/json", "User-Agent": "ship-computer"},
    )
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            return resp.status, resp.read(2000).decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read(2000).decode("utf-8", "replace")


@dataclass
class DeviceHub:
    """The configured devices, and the means to trigger them."""

    devices: list[Device]
    key: Callable[[], str | None] = stored_key
    post: Callable[[str, dict], tuple[int, str]] = _post
    by_name: dict[str, Device] = field(init=False)

    def __post_init__(self) -> None:
        self.by_name = {d.name: d for d in self.devices}

    def __bool__(self) -> bool:
        return bool(self.devices)

    def trigger(self, device: str, action: str, value: str = "") -> tuple[str, bool]:
        """Fire one device action. Returns (result text for Claude, is_error)."""
        d = self.by_name.get(device)
        if d is None:
            return f"Unknown device '{device}'. Known devices: {', '.join(self.by_name)}.", True
        a = d.actions.get(action)
        if a is None:
            return f"The {d.name} has no action '{action}'. Its actions: {', '.join(d.actions)}.", True
        if a.value and not value:
            return f"The {d.name} '{a.name}' action needs a value: {a.value}.", True
        key = self.key()
        if not key:
            return ("No IFTTT key is set up, so devices cannot be controlled. "
                    "It can be set up with: computer ifttt link"), True
        url = TRIGGER_URL.format(event=urllib.parse.quote(a.event), key=urllib.parse.quote(key, safe=""))
        payload = {"value1": value} if a.value else {}
        try:
            status, _body = self.post(url, payload)
        except OSError:
            return "IFTTT could not be reached. The command was not sent.", True
        if status in (401, 403):
            return "IFTTT rejected the key. The command was not sent. The key can be updated with: computer ifttt link", True
        if not 200 <= status < 300:
            return f"IFTTT returned an error (HTTP {status}). The command was not sent.", True
        # IFTTT confirms receipt only; the applet runs afterwards.
        return (f"Sent '{a.name}' to the {d.name}"
                + (f" with value {value}" if a.value else "")
                + ". IFTTT received it; the device usually responds within a few seconds. "
                  "Its actual state cannot be checked."), False

    # -- for Claude --

    def tool(self) -> dict:
        """The `control_device` tool, limited to the configured devices and actions."""
        actions = sorted({a for d in self.devices for a in d.actions})
        return {
            "name": "control_device",
            "description": (
                "Send a command to one of the crew member's smart-home devices through IFTTT. "
                "Only the devices and actions listed in the system prompt exist. "
                "Use it only when the crew member asks for that device to be operated."
            ),
            "eager_input_streaming": True,
            "input_schema": {
                "type": "object",
                "properties": {
                    "device": {"type": "string", "enum": [d.name for d in self.devices]},
                    "action": {"type": "string", "enum": actions},
                    "value": {"type": "string",
                              "description": "Only for actions that take a value, as described in the system prompt."},
                    "confirmed": {"type": "boolean",
                                  "description": "For devices that need confirmation: true only after the crew "
                                                 "member has confirmed this exact command in their latest request."},
                },
                "required": ["device", "action"],
                "additionalProperties": False,
            },
        }

    def prompt(self) -> str:
        """System-prompt text listing what can be controlled."""
        lines = []
        for d in self.devices:
            acts = ", ".join(f"{a.name} (value: {a.value})" if a.value else a.name for a in d.actions.values())
            lines.append(f"- {d.name}: {acts}" + ("; needs confirmation" if d.confirm else ""))
        return (
            "Devices: through IFTTT you can operate these devices with the control_device tool, and no "
            "others:\n" + "\n".join(lines) + "\n"
            "This is the only exception to the rule that you cannot control physical systems; for anything "
            "not listed, that rule still applies. Act only when asked to operate a device. If the device or "
            "action is unclear, ask one question beginning \"Please specify\". For a device that needs "
            "confirmation, first ask \"Please confirm: <the command>\" and act only if the crew member's next "
            "request confirms it. Afterwards, say in one short sentence that the command was sent; never claim "
            "the device has changed, since you cannot see it."
        )

    def run_tool(self, data: object) -> tuple[str, bool]:
        """Run one control_device call. Returns (result text, is_error)."""
        if not isinstance(data, dict):
            return "Invalid input: input must be an object", True
        device, action, value = data.get("device"), data.get("action"), data.get("value", "")
        if not isinstance(device, str) or not isinstance(action, str):
            return "Invalid input: device and action must be strings", True
        if not isinstance(value, (str, int, float)) or isinstance(value, bool):
            return "Invalid input: value must be a string", True
        device = " ".join(device.lower().split())
        d = self.by_name.get(device)
        if d is not None and d.confirm and data.get("confirmed") is not True:
            return (f"Not sent: the {d.name} needs confirmation. Ask the crew member "
                    "\"Please confirm\" with the exact command, and wait for their answer."), True
        return self.trigger(device, " ".join(action.lower().split()), str(value).strip())


def load_hub(entries: list) -> DeviceHub | None:
    """Build the hub from config, printing any problems. None if no devices are configured."""
    devices, problems = parse_devices(entries)
    for p in problems:
        print(f"[devices] {p}")
    return DeviceHub(devices) if devices else None
