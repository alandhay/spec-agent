"""One copy of the Spectrum know-how, in the prompts that need it.

``spectrum.md`` holds what is true whatever the tools: report codes, the BASIC source format,
Sinclair BASIC, the machine, machine-code practice. Two prompts carry it, between markers:

* ``specdev/coder.md`` – the workbench's coder sub-agent (tools: run_program, assemble...)
* ``.claude/agents/spectrum-dev.md`` – the Claude Code agent (tools: the specbot CLI)

A prompt may also say something two ways, chosen by a setting (specdev/settings.py) when it is loaded:

    <!-- when TEXT_FIRST -->
    the new way
    <!-- else -->
    the way it was
    <!-- end when -->

(``else`` is optional); ``resolve`` keeps the one that applies. Each cost lever in OPTIMISE.md is one.

Edit ``spectrum.md``, then copy it into both:

    python -m specdev.prompts            # rewrite the copies
    python -m specdev.prompts --check    # exit 1 if a copy is out of date (a unit test does this too)

Standard library only.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
SHARED = HERE / "spectrum.md"
TARGETS = (HERE / "coder.md", HERE.parent / ".claude" / "agents" / "spectrum-dev.md")
BEGIN = "<!-- shared: specdev/spectrum.md (edit it there, then run python -m specdev.prompts) -->"
END = "<!-- end shared -->"
BLOCK = re.compile(re.escape(BEGIN) + r"\n.*?" + re.escape(END), re.DOTALL)


def render(text: str, shared: str) -> str:
    """``text`` with its shared block replaced by ``shared``. A text without the markers is an error."""
    if len(BLOCK.findall(text)) != 1:
        raise ValueError("expected exactly one shared block")
    return BLOCK.sub(lambda _: f"{BEGIN}\n{shared.strip()}\n{END}", text)


def strip_markers(text: str) -> str:
    """The prompt as the model gets it: without the marker comments, which mean nothing to it."""
    return text.replace(BEGIN + "\n", "").replace("\n" + END, "")


_BODY = r"((?:(?!<!-- when |<!-- else -->|<!-- end when -->).)*?)"     # no block markers inside: the innermost
WHEN = re.compile(r"<!-- when ([A-Z_]+) -->\n" + _BODY + r"(?:<!-- else -->\n" + _BODY + r")?<!-- end when -->\n?",
                  re.DOTALL)


def resolve(text: str, on: set[str] | frozenset[str] = frozenset()) -> str:
    """``text`` with each ``when`` block replaced by its first part if its name is ``on``, else its ``else``
    part. Blocks may sit inside one another: the innermost are settled first."""
    while True:
        done = WHEN.sub(lambda m: m.group(2) if m.group(1) in on else (m.group(3) or ""), text)
        if done == text:
            return done
        text = done


def flags_in(text: str) -> set[str]:
    """The names the text's ``when`` blocks are chosen by."""
    return set(re.findall(r"<!-- when ([A-Z_]+) -->", text))


def sections(text: str) -> dict[str, str]:
    """The ``## `` sections of a markdown text by heading (without the hashes), each with its heading line."""
    parts = re.split(r"(?m)^(## .*)\n", text)
    return {parts[i][3:].strip(): parts[i] + "\n" + parts[i + 1] for i in range(1, len(parts), 2)}


def without_sections(text: str, headings: set[str]) -> str:
    """``text`` without the ``## `` sections named (each up to the next heading of level 1 or 2)."""
    return re.sub(r"(?ms)^## (" + "|".join(re.escape(h) for h in headings) + r")\n.*?(?=^#{1,2} |\Z)", "", text)


def stale(targets=TARGETS, shared_path: Path = SHARED) -> list[Path]:
    """The copies that differ from spectrum.md."""
    shared = shared_path.read_text(encoding="utf-8")
    return [t for t in targets if render(t.read_text(encoding="utf-8"), shared) != t.read_text(encoding="utf-8")]


def sync(targets=TARGETS, shared_path: Path = SHARED) -> list[Path]:
    """Rewrite the copies that are out of date; returns them."""
    changed = stale(targets, shared_path)
    shared = shared_path.read_text(encoding="utf-8")
    for target in changed:
        target.write_text(render(target.read_text(encoding="utf-8"), shared), encoding="utf-8", newline="\n")
    return changed


def main(argv: list[str]) -> int:
    if "--check" in argv:
        out = stale()
        for path in out:
            print(f"out of date: {path}")
        return 1 if out else 0
    for path in sync():
        print(f"updated {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
