"""The sign-in page's look (Cognito managed login) in the workbench's style: writes it into deploy/specdev.yaml.

    python deploy/branding/build.py           write the Branding resource's Settings and Assets into the template
    python deploy/branding/build.py --check   exit 1 if the template is not what this would write (a test runs it)

The colours are the workbench's (specdev/static/app.css :root, the SpecDev Workbench design system); the
pictures are the SVG files beside this one. Cognito takes colours as RRGGBBAA without '#', and pictures as
base64. Only the settings that differ from Cognito's own are given; it keeps its defaults for the rest.
Managed login cannot load web fonts, so the page's text is in Cognito's own face.

To apply it: python deploy/update_stack.py (each stack; SPECDEV_STACK=specdev-full for the other), or
deploy/pipeline.py's release, which does not update stacks: run update_stack.py after merging.
"""

from __future__ import annotations

import base64
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
TEMPLATE = HERE.parent / "specdev.yaml"
START = "      # -- branding: written by deploy/branding/build.py, edit that instead --\n"
END = "      # -- end of branding --\n"

# The workbench's colours (app.css :root).
BG, PANEL, RAISED, CHIP = "111214", "18191d", "1f2126", "23252b"
LINE, LINE_2, BOX = "26282e", "2a2d34", "30333b"
TEXT, TEXT_2, DIM, MUTED = "e9e8e4", "d9d8d4", "b9bac0", "8e9099"
ACCENT, ACCENT_HOVER, ACCENT_DOWN, ON_ACCENT = "ffd400", "ffe04d", "e6bf00", "111111"
GOOD, GOOD_TINT, BAD, BAD_TEXT, BAD_TINT = "3ddc84", "14261c", "ff5a52", "ff7d76", "2a1919"
WORK = "4cc9ff"


def c(hex6: str, alpha: str = "ff") -> str:
    return hex6 + alpha


def palette() -> dict:
    """One colour scheme; given for both modes, so the page looks the same whatever the browser prefers."""
    return {
        "components": {
            "pageBackground": {"color": c(BG)},
            "pageText": {"headingColor": c(TEXT), "bodyColor": c(TEXT_2), "descriptionColor": c(MUTED)},
            "form": {"backgroundColor": c(PANEL), "borderColor": c(LINE)},
            "primaryButton": {
                "defaults": {"backgroundColor": c(ACCENT), "textColor": c(ON_ACCENT)},
                "hover": {"backgroundColor": c(ACCENT_HOVER), "textColor": c(ON_ACCENT)},
                "active": {"backgroundColor": c(ACCENT_DOWN), "textColor": c(ON_ACCENT)},
                "disabled": {"backgroundColor": c(CHIP), "borderColor": c(LINE_2)},
            },
            "secondaryButton": {
                "defaults": {"backgroundColor": c(PANEL), "borderColor": c(BOX), "textColor": c(TEXT)},
                "hover": {"backgroundColor": c(RAISED), "borderColor": c(MUTED), "textColor": c(TEXT)},
                "active": {"backgroundColor": c(CHIP), "borderColor": c(MUTED), "textColor": c(TEXT)},
            },
            "alert": {"error": {"backgroundColor": c(BAD_TINT), "borderColor": c(BAD)}},
        },
        "componentClasses": {
            "input": {"defaults": {"backgroundColor": c(BG), "borderColor": c(BOX)}, "placeholderColor": c(MUTED)},
            "inputLabel": {"textColor": c(DIM)},
            "inputDescription": {"textColor": c(MUTED)},
            "focusState": {"borderColor": c(ACCENT)},
            "link": {"defaults": {"textColor": c(WORK)}, "hover": {"textColor": c(TEXT)}},
            "divider": {"borderColor": c(LINE)},
            "optionControls": {"defaults": {"backgroundColor": c(BG), "borderColor": c(BOX)},
                               "selected": {"backgroundColor": c(ACCENT), "foregroundColor": c(ON_ACCENT)}},
            "dropDown": {"defaults": {"itemBackgroundColor": c(RAISED)},
                         "hover": {"itemBackgroundColor": c(CHIP), "itemBorderColor": c(BOX), "itemTextColor": c(TEXT)},
                         "match": {"itemBackgroundColor": c(CHIP), "itemTextColor": c(ACCENT)}},
            "statusIndicator": {
                "error": {"backgroundColor": c(BAD_TINT), "borderColor": c(BAD), "indicatorColor": c(BAD_TEXT)},
                "success": {"backgroundColor": c(GOOD_TINT), "borderColor": c(GOOD), "indicatorColor": c(GOOD)},
                "warning": {"backgroundColor": c(CHIP), "borderColor": c(ACCENT), "indicatorColor": c(ACCENT)},
            },
        },
    }


def with_modes(colours: dict) -> dict:
    """Cognito keeps each colour under lightMode and darkMode inside each component: put the palette in both."""
    out: dict = {}
    for group, parts in colours.items():
        out[group] = {name: {"lightMode": values, "darkMode": values} for name, values in parts.items()}
    return out


def settings() -> dict:
    s = with_modes(palette())
    comp, classes = s["components"], s["componentClasses"]
    comp["form"].update({"borderRadius": 12.0, "logo": {"enabled": True, "location": "CENTER", "position": "TOP",
                                                       "formInclusion": "IN"}})
    comp["pageBackground"]["image"] = {"enabled": True}
    comp["alert"]["borderRadius"] = 8.0
    comp["favicon"] = {"enabledTypes": ["SVG"]}
    classes["buttons"] = {"borderRadius": 7.0}
    classes["input"]["borderRadius"] = 7.0
    classes["dropDown"]["borderRadius"] = 8.0
    return {
        "categories": {
            "global": {"colorSchemeMode": "DARK", "spacingDensity": "REGULAR",
                       "pageHeader": {"enabled": False}, "pageFooter": {"enabled": False}},
            "form": {"displayGraphics": False, "location": {"horizontal": "CENTER", "vertical": "CENTER"}},
        },
        **s,
    }


# Cognito refuses a logo wider than 4:1 (logo.svg is 144 x 36).
ASSETS = [("FORM_LOGO", "logo.svg"), ("PAGE_BACKGROUND", "background.svg"), ("FAVICON_SVG", "favicon.svg")]


def block() -> str:
    lines = ["      Settings:\n"]
    lines += ["        " + line + "\n" for line in json.dumps(settings(), indent=2).splitlines()]
    lines.append("      Assets:\n")
    for category, name in ASSETS:
        svg = (HERE / name).read_bytes().replace(b"\r\n", b"\n")      # the same on any checkout
        data = base64.b64encode(svg).decode()
        for mode in ("DARK", "LIGHT"):
            lines += [f"        - Category: {category}\n", f"          ColorMode: {mode}\n",
                      "          Extension: SVG\n", f"          Bytes: {data}\n"]
    return START + "".join(lines) + END


def written(text: str) -> str:
    if START in text:
        head, rest = text.split(START, 1)
        tail = rest.split(END, 1)[1]
        return head + block() + tail
    marker = "      UseCognitoProvidedValues: true\n"      # the first time: replaces Cognito's own style
    if text.count(marker) != 1:
        sys.exit("cannot find where the branding goes in deploy/specdev.yaml")
    return text.replace(marker, block())


def main(argv: list[str]) -> int:
    text = TEMPLATE.read_text(encoding="utf-8")
    new = written(text)
    if "--check" in argv:
        if new != text:
            print("deploy/specdev.yaml is out of date with deploy/branding: run python deploy/branding/build.py")
            return 1
        return 0
    TEMPLATE.write_text(new, encoding="utf-8", newline="\n")
    print(f"wrote the branding into {TEMPLATE.name} ({len(new):,} characters)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
