"""The cost levers (specdev/OPTIMISE.md): each is a setting, and with every one off the agent is as it was."""

from __future__ import annotations

import io
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from specdev import agent, playtest, prompts, settings

LEVERS = ("BRIEF_ONCE", "LEAD_SMALL_JOBS", "TEXT_FIRST", "SLIM_PROMPTS")


@pytest.fixture
def off(monkeypatch):
    for name in LEVERS:
        monkeypatch.setattr(settings, name, False)
    for name in ("LEAD_MODEL", "CODER_MODEL", "LEAD_EFFORT", "CODER_EFFORT"):
        monkeypatch.setattr(settings, name, "")
    monkeypatch.delenv("SPECDEV_MODEL", raising=False)
    monkeypatch.delenv("ANTHROPIC_MODEL", raising=False)
    return monkeypatch


# -- prompt variants ---------------------------------------------------------------------------

def test_resolve_keeps_the_part_that_applies_inner_blocks_first():
    text = ("a\n<!-- when X -->\nnew\n<!-- when Y -->\ninner\n<!-- else -->\nouter\n<!-- end when -->\n"
            "<!-- else -->\nold\n<!-- end when -->\nb\n<!-- when Y -->\nonly y\n<!-- end when -->\nc\n")
    assert prompts.resolve(text) == "a\nold\nb\nc\n"
    assert prompts.resolve(text, {"X"}) == "a\nnew\nouter\nb\nc\n"
    assert prompts.resolve(text, {"X", "Y"}) == "a\nnew\ninner\nb\nonly y\nc\n"
    assert prompts.flags_in(text) == {"X", "Y"}


def test_every_lever_in_the_prompts_is_a_setting():
    used = prompts.flags_in(agent.LEAD_SOURCE) | prompts.flags_in(agent.CODER_SOURCE)
    assert used <= set(agent.FLAGS) and set(agent.FLAGS) <= {n for n in dir(settings) if n.isupper()}


def test_with_every_lever_off_the_prompts_are_unchanged(off):
    assert agent.lead_prompt() == agent.PROMPT and agent.coder_prompt() == agent.CODER_PROMPT
    for text in (agent.PROMPT, agent.CODER_PROMPT):
        assert "<!--" not in text
    assert "Do not write or edit program files yourself" in agent.PROMPT
    assert "Give a small request one call" in agent.PROMPT and "## Your tools" in agent.PROMPT
    assert "Screenshot anything visual" in agent.CODER_PROMPT and "## The machine" in agent.CODER_PROMPT


def test_each_lever_changes_its_own_wording(off):
    off.setattr(settings, "BRIEF_ONCE", True)
    assert "once per request" in agent.lead_prompt() and "Give a small request one call" not in agent.lead_prompt()
    off.setattr(settings, "LEAD_SMALL_JOBS", True)
    assert "small change" in agent.lead_prompt() and "Do not write or edit" not in agent.lead_prompt()
    off.setattr(settings, "TEXT_FIRST", True)
    assert "screenshot only what text cannot show" in agent.coder_prompt()
    assert "Screenshot anything visual" not in agent.coder_prompt()
    off.setattr(settings, "SLIM_PROMPTS", True)
    coder, lead = agent.coder_prompt(), agent.lead_prompt()
    assert "## The machine" not in coder and "## Machine-code practice" not in coder
    assert "## Sinclair BASIC" in coder and "## Report codes" in coder and "reference(topic)" in coder
    assert "## Your tools" not in lead and len(coder) < len(agent.CODER_PROMPT) - 3000
    for text in (coder, lead):
        assert "<!--" not in text


def test_the_reference_tool_gives_the_parts_left_out():
    assert agent.reference("the machine").startswith("## The machine")
    assert agent.reference("Machine code").startswith("## Machine-code practice")
    assert "No such part" in agent.reference("cheats")


# -- models, thinking, effort ---------------------------------------------------------------------

def test_models_fall_back_to_what_there_was(off):
    assert agent.models() == (None, None)
    off.setenv("SPECDEV_MODEL", "m-sonnet")
    assert agent.models() == ("m-sonnet", None)                 # the coder inherits the lead's, as before
    off.setattr(settings, "LEAD_MODEL", "m-haiku")
    assert agent.models() == ("m-haiku", "m-sonnet")             # moving the lead does not move the coder
    off.delenv("SPECDEV_MODEL")
    off.setenv("ANTHROPIC_MODEL", "global.sonnet")
    assert agent.models() == ("m-haiku", "global.sonnet")        # hosted: Claude Code's own model
    off.setattr(settings, "CODER_MODEL", "m-opus")
    assert agent.models() == ("m-haiku", "m-opus")


def test_thinking_off_is_off_and_anything_else_as_before(monkeypatch):
    monkeypatch.setattr(agent, "THINKING_TOKENS", 0)
    assert agent.thinking() == {"thinking": {"type": "disabled"}}
    monkeypatch.setattr(agent, "THINKING_TOKENS", 4000)
    assert agent.thinking() == {"max_thinking_tokens": 4000}
    assert agent.effort("low") == "low" and agent.effort("") is None and agent.effort("lots") is None


def options(tmp_path: Path):
    session = agent.Session.__new__(agent.Session)
    session.bench = SimpleNamespace(programs=tmp_path, home=tmp_path)
    session.memory, session.projects, session._resume = None, None, None
    return session._options()


def test_the_options_carry_each_agents_model_and_effort(off, tmp_path):
    plain = options(tmp_path)
    coder = plain.agents[agent.CODER]
    assert plain.model is None and coder.model is None and coder.effort is None and plain.effort is None
    assert plain.system_prompt.startswith(agent.PROMPT) and coder.prompt == agent.CODER_PROMPT
    off.setenv("ANTHROPIC_MODEL", "global.anthropic.claude-sonnet-5")
    off.setattr(settings, "LEAD_MODEL", "global.anthropic.claude-haiku-5-5")
    off.setattr(settings, "LEAD_EFFORT", "low")
    off.setattr(settings, "CODER_EFFORT", "medium")
    off.setattr(settings, "SLIM_PROMPTS", True)
    tuned = options(tmp_path)
    coder = tuned.agents[agent.CODER]
    assert tuned.model == "global.anthropic.claude-haiku-5-5" and coder.model == "global.anthropic.claude-sonnet-5"
    assert tuned.effort == "low" and coder.effort == "medium"
    assert f"mcp__{agent.SERVER}__reference" in coder.tools and "## The machine" not in coder.prompt


def test_haiku_and_sonnet_calls_are_priced_in_their_own_classes():
    from specdev import admin, credits
    card = credits.card()
    assert card.class_of("global.anthropic.claude-haiku-5-5") == "quick"
    assert card.class_of("global.anthropic.claude-sonnet-5") == "standard"
    assert admin.family("global.anthropic.claude-haiku-5-5") == "Haiku"
    used = {"global.anthropic.claude-haiku-5-5": {"output": 1000}, "global.anthropic.claude-sonnet-5": {"output": 1000}}
    quick, standard = (card.classes[c]["cycles"]["output"] for c in ("quick", "standard"))
    assert quick < standard and card.cycles(used) == pytest.approx((quick + standard) / 1000)


# -- the filmstrip the model sees -----------------------------------------------------------------

def test_the_filmstrip_can_be_smaller_and_shorter():
    shots = [playtest.Shot(i * 0.1, Image.new("RGB", (320, 240), (i * 10, 0, 0)), ("P",)) for i in range(20)]
    full = Image.open(io.BytesIO(playtest.filmstrip(shots)))
    small = Image.open(io.BytesIO(playtest.filmstrip(shots, count=6, scale=0.5)))
    assert full.size == (4 * 320 + 3 * 4, 3 * (240 + playtest.LABEL) + 2 * 4)
    assert small.size == (4 * 160 + 3 * 4, 2 * (120 + playtest.LABEL) + 4)
    assert small.size[0] * small.size[1] < full.size[0] * full.size[1] / 4


def test_the_hour_long_cache_is_asked_for_only_when_set(off, tmp_path):
    off.setattr(settings, "CACHE_1H", False)
    assert "ENABLE_PROMPT_CACHING_1H" not in options(tmp_path).env
    off.setattr(settings, "CACHE_1H", True)
    assert options(tmp_path).env["ENABLE_PROMPT_CACHING_1H"] == "1"
