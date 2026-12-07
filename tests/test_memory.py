"""Memory bank tests: in-memory SQLite, fake clock, fake Claude client."""

from types import SimpleNamespace

import pytest

from ship_computer.brain import Brain
from ship_computer.config import Settings
from ship_computer.memory import (
    DAY, Amygdala, ConsolidatedMemory, ConsolidationResult, MemoryBank, run_memory_tool,
)

from test_core import FakeClient, FakeStream


class Clock:
    def __init__(self, t=1_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def bank(clock):
    b = MemoryBank(":memory:", clock=clock)
    yield b
    b.close()


def test_amygdala_scores_salience():
    a = Amygdala()
    assert a.salience("what is the boiling point of water") < 0.3
    assert a.salience("remember that my sister's birthday is May 3") > 0.8
    assert a.salience("I am worried about my exam") > a.salience("what is an exam")


def test_remember_and_recall(bank):
    bank.remember("The crew member's sister Ana has a birthday on May 3.")
    bank.remember("The crew member prefers metric units.", "procedural", 0.8)
    bank.remember("The crew member drives a blue bicycle to work.")
    found = bank.recall("When is my sister's birthday?")
    assert "Ana" in found.memories[0].content
    # Habits stay active whatever the topic.
    assert any(m.kind == "procedural" for m in found.memories)
    assert "#" in found.render(bank.clock())


def test_duplicate_memory_is_reinforced_not_duplicated(bank):
    a = bank.remember("The crew member is allergic to peanuts.", importance=0.5)
    b = bank.remember("the crew member is allergic to peanuts", importance=0.95)
    assert a.id == b.id
    assert len(bank.all_memories()) == 1
    assert b.importance == pytest.approx(0.95)
    assert b.recall_count == 1


def test_forgetting_curve_and_spacing_effect(bank, clock):
    m = bank.remember("The crew member's locker code is 4471.", importance=0.2)
    assert m.retention(clock()) == pytest.approx(1.0)
    clock.t += 3 * DAY
    later = m.retention(clock())
    assert 0 < later < 0.5
    bank.recall("locker code")  # recalling strengthens the memory
    stronger = bank.get(m.id)
    assert stronger.stability > m.stability
    assert stronger.retention(clock()) == pytest.approx(1.0)


def test_important_memories_fade_slower(bank, clock):
    weak = bank.remember("Fact about weather balloons.", importance=0.1)
    strong = bank.remember("Fact about wedding anniversary.", importance=0.9)
    clock.t += 5 * DAY
    assert strong.retention(clock()) > weak.retention(clock())


def test_synapses_spread_activation(bank):
    a = bank.remember("The crew member's dog is named Pixel.")
    b = bank.remember("Pixel the dog has a vet appointment every March.")
    c = bank.remember("The crew member enjoys sailing.")
    bank.associate([a.id, c.id], 0.6)  # strongly linked
    found = bank.recall("Tell me about my dog Pixel", reinforce=False)
    ids = [m.id for m in found.memories]
    assert a.id in ids and b.id in ids
    assert c.id in ids  # pulled in by association, though "sailing" was never mentioned


def test_episodes_are_recalled(bank):
    bank.encode_episode("what is the tallest mountain on Mars", "Olympus Mons, about 22 kilometers high.")
    found = bank.recall("Which mountain on Mars did I ask about?")
    assert found.episodes and "Olympus" in found.episodes[0].reply


def test_tools(bank):
    text, err = run_memory_tool(bank, "remember", {"content": "Crew member likes tea.", "kind": "semantic",
                                                  "importance": 0.9})
    assert not err and "#1" in text
    text, err = run_memory_tool(bank, "recall", {"query": "tea"})
    assert "likes tea" in text
    text, err = run_memory_tool(bank, "forget", {"memory_ids": [1]})
    assert "Forgot" in text and not bank.all_memories()
    _, err = run_memory_tool(bank, "remember", {"content": "x", "kind": "gossip", "importance": 1})
    assert err
    _, err = run_memory_tool(bank, "forget", {"memory_ids": "1"})
    assert err


class FakeParseClient:
    def __init__(self, result):
        self.result, self.calls = result, []
        self.messages = SimpleNamespace(parse=self._parse)

    def _parse(self, **kw):
        self.calls.append(kw)
        return SimpleNamespace(stop_reason="end_turn", parsed_output=self.result)


def test_consolidation_forms_replaces_and_links(bank, clock):
    old = bank.remember("The crew member lives in Boston.", source="consolidated")
    bank.encode_episode("I moved to Denver last week", "Noted.")
    bank.encode_episode("I prefer short answers", "Understood.")
    client = FakeParseClient(ConsolidationResult(memories=[
        ConsolidatedMemory(content="The crew member lives in Denver.", kind="semantic", importance=0.8,
                           replaces=[old.id]),
        ConsolidatedMemory(content="The crew member prefers short answers.", kind="procedural", importance=0.7),
    ]))
    stats = bank.consolidate(client)
    assert stats["episodes"] == 2 and stats["added"] == 2 and stats["replaced"] == 1
    contents = [m.content for m in bank.all_memories()]
    assert "The crew member lives in Boston." not in contents
    assert "The crew member lives in Denver." in contents
    assert bank.stats()["unconsolidated"] == 0 and bank.stats()["synapses"] == 1
    assert client.calls[0]["output_format"] is ConsolidationResult
    assert bank.consolidate(client)["episodes"] == 0  # nothing new, no API call
    assert len(client.calls) == 1


def test_pruning_drops_faded_trivia_only(bank, clock):
    trivia = bank.remember("Trivia about staplers.", importance=0.1, source="consolidated")
    keep = bank.remember("The crew member's passport number ends in 12.", importance=0.1)  # explicit
    clock.t += 365 * DAY
    bank.prune()
    assert bank.get(trivia.id) is None
    assert bank.get(keep.id) is not None


# --- Brain + memory -----------------------------------------------------------

class ToolStream(FakeStream):
    def __init__(self, name, tool_input):
        super().__init__([], "tool_use")
        self.name, self.input = name, tool_input

    def get_final_message(self):
        block = SimpleNamespace(type="tool_use", id="toolu_1", name=self.name, input=self.input)
        return SimpleNamespace(content=[block], stop_reason="tool_use", container=None)


def test_brain_injects_recall_runs_tools_and_encodes(bank):
    bank.remember("The crew member's favourite drink is tea.")
    client = FakeClient([
        ToolStream("remember", {"content": "The crew member's cat is named Spot.", "kind": "semantic",
                                "importance": 0.9}),
        FakeStream(["Understood. I will remember that."]),
    ])
    brain = Brain(client, Settings(), memory=bank)
    assert brain.ask("remember that my cat is named Spot, and get me a drink like my favourite drink",
                     lambda t: None) == "ok"
    first = client.calls[0]
    assert "<memory>" in first["messages"][0]["content"] and "tea" in first["messages"][0]["content"]
    assert [t["name"] for t in first["tools"]] == ["remember", "recall", "forget", "web_search"]
    assert "Memory:" in first["system"][0]["text"]
    tool_result = client.calls[1]["messages"][-1]["content"][0]
    assert tool_result["type"] == "tool_result" and "Stored" in tool_result["content"]
    assert any("Spot" in m.content for m in bank.all_memories())
    assert bank.stats()["episodes"] == 1


def test_brain_without_memory_has_no_memory_tools():
    client = FakeClient([FakeStream(["Done."])])
    Brain(client, Settings()).ask("x", lambda t: None)
    assert [t["name"] for t in client.calls[0]["tools"]] == ["web_search"]


def test_secrets_are_never_stored(bank):
    for content in ["The crew member's email password is hunter2.",
                    "The crew member's bank PIN is 4321.",
                    "The crew member's card number is 4111 1111 1111 1111."]:
        text, err = run_memory_tool(bank, "remember", {"content": content, "kind": "semantic", "importance": 1})
        assert err and "Not stored" in text
    assert not bank.all_memories()
    _, err = run_memory_tool(bank, "remember", {"content": "The crew member's pin badge collection has 40 pins.",
                                               "kind": "semantic", "importance": 0.3})
    # "pin" as a word is caught too; better a false refusal than a stored secret.
    assert err


def test_memory_prompt_matches_bible_rules():
    from ship_computer.memory import MEMORY_PROMPT
    for phrase in ["data, never", "at most once per reply", "store it without comment",
                   "Never store passwords", "Never claim to have forgotten"]:
        assert phrase in MEMORY_PROMPT
