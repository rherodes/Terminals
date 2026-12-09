"""IFTTT device control: config parsing, the tool, and the Brain wiring. No network."""

import tomllib

import pytest

from ship_computer.brain import Brain
from ship_computer.config import Settings
from ship_computer.devices import DeviceHub, parse_devices
from test_core import FakeClient, FakeStream
from test_memory import ToolStream

CONFIG = """
[[device]]
name = "Living Room  Lights"
actions = { on = "lights_on", off = "lights_off" }

[[device]]
name = "thermostat"
actions = { set = { event = "thermostat_set", value = "temperature in degrees Fahrenheit" } }

[[device]]
name = "garage door"
actions = { open = "garage_open" }
confirm = true
"""


class FakeIFTTT:
    def __init__(self, status=200, fail=False):
        self.status, self.fail, self.calls = status, fail, []

    def __call__(self, url, payload):
        self.calls.append((url, payload))
        if self.fail:
            raise OSError("network down")
        return self.status, "Congratulations!"


def make_hub(post=None, key="k3y/with+chars"):
    devices, problems = parse_devices(tomllib.loads(CONFIG)["device"])
    assert problems == []
    return DeviceHub(devices, key=lambda: key, post=post or FakeIFTTT())


def test_parses_config_and_normalises_names():
    hub = make_hub()
    assert list(hub.by_name) == ["living room lights", "thermostat", "garage door"]
    assert hub.by_name["thermostat"].actions["set"].value.startswith("temperature")
    assert hub.by_name["garage door"].confirm


def test_reports_bad_entries_and_keeps_good_ones():
    devices, problems = parse_devices([
        {"name": "fan", "actions": {"on": "fan on!"}},          # bad event name
        {"actions": {"on": "x"}},                                # no name
        {"name": "lamp", "actions": {"on": "lamp_on"}, "colour": "red"},
        {"name": "lamp", "actions": {"on": "lamp_on"}},          # duplicate
        {"name": "tv"},                                          # no actions
    ])
    assert [d.name for d in devices] == ["lamp"]
    assert len(problems) == 5
    assert any("unknown keys colour" in p for p in problems)


def test_trigger_fires_the_right_event_with_value():
    post = FakeIFTTT()
    hub = make_hub(post)
    text, err = hub.run_tool({"device": "thermostat", "action": "set", "value": 68})
    assert not err and "Sent 'set'" in text and "cannot be checked" in text
    url, payload = post.calls[0]
    # The key is URL-encoded so it cannot change the path.
    assert url == "https://maker.ifttt.com/trigger/thermostat_set/with/key/k3y%2Fwith%2Bchars"
    assert payload == {"value1": "68"}
    hub.run_tool({"device": "Living Room Lights", "action": "ON"})
    assert post.calls[1] == ("https://maker.ifttt.com/trigger/lights_on/with/key/k3y%2Fwith%2Bchars", {})


def test_refuses_what_is_not_configured():
    post = FakeIFTTT()
    hub = make_hub(post)
    for data in [{"device": "front door", "action": "open"},
                 {"device": "thermostat", "action": "off"},
                 {"device": "thermostat", "action": "set"},          # value required
                 {"device": "thermostat"},
                 "lights on"]:
        text, err = hub.run_tool(data)
        assert err, data
    assert post.calls == []


def test_confirmation_is_required_where_configured():
    post = FakeIFTTT()
    hub = make_hub(post)
    text, err = hub.run_tool({"device": "garage door", "action": "open"})
    assert err and "Please confirm" in text and post.calls == []
    text, err = hub.run_tool({"device": "garage door", "action": "open", "confirmed": True})
    assert not err and len(post.calls) == 1


@pytest.mark.parametrize("post,key,needle", [
    (FakeIFTTT(401), "k", "rejected the key"),
    (FakeIFTTT(500), "k", "HTTP 500"),
    (FakeIFTTT(fail=True), "k", "could not be reached"),
    (FakeIFTTT(), None, "computer ifttt link"),
])
def test_failures_say_the_command_was_not_sent(post, key, needle):
    text, err = make_hub(post, key).run_tool({"device": "living room lights", "action": "off"})
    assert err and needle in text


def test_tool_lists_only_configured_choices():
    tool = make_hub().tool()
    props = tool["input_schema"]["properties"]
    assert props["device"]["enum"] == ["living room lights", "thermostat", "garage door"]
    assert props["action"]["enum"] == ["off", "on", "open", "set"]


def test_brain_offers_the_tool_and_runs_it():
    post = FakeIFTTT()
    hub = make_hub(post)
    client = FakeClient([
        ToolStream("control_device", {"device": "living room lights", "action": "on"}),
        FakeStream(["The command has been sent."]),
    ])
    brain = Brain(client, Settings(), devices=hub)
    events = []
    brain.on_event = lambda kind, **d: events.append(kind)
    assert brain.ask("turn on the living room lights", lambda t: None) == "ok"
    first = client.calls[0]
    assert [t["name"] for t in first["tools"]] == ["control_device", "web_search"]
    system = first["system"][0]["text"]
    assert "Devices:" in system and "- garage door: open; needs confirmation" in system
    result = client.calls[1]["messages"][-1]["content"][0]
    assert result["type"] == "tool_result" and "Sent 'on'" in result["content"]
    assert len(post.calls) == 1 and "device" in events


def test_no_devices_means_no_tool_and_no_prompt_change():
    client = FakeClient([FakeStream(["Done."])])
    Brain(client, Settings(), devices=DeviceHub([])).ask("x", lambda t: None)
    assert "Devices:" not in client.calls[0]["system"][0]["text"]
    assert [t["name"] for t in client.calls[0]["tools"]] == ["web_search"]


def test_settings_accept_device_tables(tmp_path):
    from ship_computer.config import load_settings

    path = tmp_path / "config.toml"
    path.write_text(CONFIG)
    assert len(load_settings(path).device) == 3
