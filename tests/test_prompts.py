"""The Spectrum know-how is kept once (specdev/spectrum.md) and copied into both agents' prompts."""

import pytest

from specdev import prompts
from specdev.agent import CODER_PROMPT


def test_both_prompts_carry_the_current_reference():
    assert prompts.stale() == [], "run: python -m specdev.prompts"


def test_the_coder_gets_the_reference_without_the_markers():
    assert "## Sinclair BASIC" in CODER_PROMPT and "## Report codes" in CODER_PROMPT
    assert "<!--" not in CODER_PROMPT


def test_render_and_sync(tmp_path):
    shared, target = tmp_path / "s.md", tmp_path / "t.md"
    shared.write_text("NEW\n")
    target.write_text(f"intro\n{prompts.BEGIN}\nOLD\n{prompts.END}\noutro\n")
    assert prompts.stale([target], shared) == [target]
    assert prompts.sync([target], shared) == [target]
    assert target.read_text() == f"intro\n{prompts.BEGIN}\nNEW\n{prompts.END}\noutro\n"
    assert prompts.stale([target], shared) == []
    with pytest.raises(ValueError):
        prompts.render("no markers here", "x")
