"""The sign-in page's branding in deploy/specdev.yaml is what deploy/branding/build.py writes."""

import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def load():
    spec = importlib.util.spec_from_file_location("branding_build", ROOT / "deploy" / "branding" / "build.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_template_matches_branding_files():
    assert load().main(["--check"]) == 0


def test_colours_are_rrggbbaa_and_both_modes_match():
    build = load()
    settings = build.settings()

    def colours(node):
        if isinstance(node, dict):
            for key, value in node.items():
                if isinstance(value, str) and key.lower().endswith("color"):
                    yield value
                else:
                    yield from colours(value)

    found = list(colours(settings))
    assert found and all(len(v) == 8 and int(v, 16) >= 0 for v in found)
    for group in ("components", "componentClasses"):
        for part in settings[group].values():
            if "lightMode" in part:
                assert part["lightMode"] == part["darkMode"]
    assert len(json.dumps(settings)) < 20000
