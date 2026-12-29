"""Play-testing: hold keys on a running program while recording the screen, so the agent can see a game move.

A script is a list of steps, separated by ``;`` or new lines:

    wait 50                 do nothing for 50 frames (a frame is 1/50 s)
    hold P 25               hold P down for 25 frames
    hold CAPS_SHIFT+5 10    hold a chord
    tap ENTER               a short press (3 frames)

The keys are played on a thread of their own while the screen is captured every few frames, then
for half a second after the last step. What comes back:

* ``describe``: a timeline, for each moment the keys held and where the screen changed (in character
  rows and columns of the 32 x 24 display), with runs of unchanged frames collapsed, and plain
  warnings (the screen never changed; the program stopped);
* ``filmstrip``: up to 12 frames in a grid, each labelled with its time and the keys held;
* ``gif``: every frame, as an animation for the page's strip of runs.

Needs only PIL and specbot's key names; the emulator is anything with ``screenshot()`` and
``press(*keys, hold_frames=)``.
"""

from __future__ import annotations

import io
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

from PIL import Image, ImageChops, ImageDraw

from specbot.emulator import FRAME_S
from specbot.keys import resolve_chord

MAX_FRAMES = 1500          # 30 seconds of play
MAX_STEPS = 200
MAX_SHOTS = 150            # frames kept; the interval grows to stay under it
TAP_FRAMES = 3
TAIL_FRAMES = 25           # keep watching this long after the last step
DISPLAY = (32, 24, 256, 192)   # the 256 x 192 display inside a 320 x 240 screenshot (x, y, width, height)
STRIP = 12                 # frames in the filmstrip
COLUMNS = 4
LABEL = 14                 # pixels of label above each filmstrip frame


class PlayError(ValueError):
    """A script that cannot be played; the message is for the agent."""


@dataclass(frozen=True)
class Step:
    keys: tuple[str, ...]      # empty: wait
    frames: int
    text: str


@dataclass
class Shot:
    t: float                   # seconds since the play-test started
    image: Image.Image
    keys: tuple[str, ...]      # held when it was taken


_STEP = re.compile(r"(?i)(?:(wait)\s+(\d+)|(hold)\s+(\S+)\s+(\d+)|(tap)\s+(\S+))")


def parse(script: str) -> list[Step]:
    steps = []
    for part in re.split(r"[;\n]", script or ""):
        part = " ".join(part.split())
        if not part:
            continue
        m = _STEP.fullmatch(part)
        if not m:
            raise PlayError(f"Cannot read the step {part!r}: use 'wait FRAMES', 'hold KEYS FRAMES' or 'tap KEYS' "
                            "(keys joined with +, e.g. hold CAPS_SHIFT+5 10).")
        if m.group(1):
            keys, frames = (), int(m.group(2))
        else:
            name = m.group(4) or m.group(7)
            try:
                keys = resolve_chord(name)
            except ValueError as exc:
                raise PlayError(f"In {part!r}: {exc}.") from None
            frames = int(m.group(5)) if m.group(3) else TAP_FRAMES
        if frames < 1:
            raise PlayError(f"In {part!r}: give at least one frame.")
        steps.append(Step(tuple(keys), frames, part))
    if not steps:
        raise PlayError("The script has no steps.")
    if len(steps) > MAX_STEPS:
        raise PlayError(f"At most {MAX_STEPS} steps.")
    total = sum(s.frames for s in steps)
    if total > MAX_FRAMES:
        raise PlayError(f"The script lasts {total} frames; at most {MAX_FRAMES} ({MAX_FRAMES // 50} seconds).")
    return steps


def interval_frames(steps: list[Step], every_frames: int) -> int:
    """Frames between captures: as asked (at least 2), made longer so a long script keeps at most MAX_SHOTS."""
    total = sum(s.frames for s in steps) + TAIL_FRAMES
    return max(2, int(every_frames), -(-total // MAX_SHOTS))


def record(emu, steps: list[Step], every_frames: int = 5, *, cancelled: Callable[[], bool] = lambda: False,
           clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep) -> list[Shot]:
    """Play the steps on ``emu`` while capturing its screen; returns the captures in order."""
    every = interval_frames(steps, every_frames) * FRAME_S
    lock = threading.Lock()
    held: list[tuple[str, ...]] = [()]
    done = threading.Event()
    failed: list[BaseException] = []

    def play() -> None:
        try:
            for step in steps:
                if cancelled():
                    break
                if step.keys:
                    with lock:
                        held[0] = step.keys
                    try:
                        emu.press(*step.keys, hold_frames=step.frames)
                    finally:
                        with lock:
                            held[0] = ()
                else:
                    sleep(step.frames * FRAME_S)
        except BaseException as exc:          # reported on the caller's thread
            failed.append(exc)
        finally:
            done.set()

    start = clock()
    player = threading.Thread(target=play, daemon=True, name="specdev-play")
    player.start()
    shots: list[Shot] = []
    tail_end = None
    while True:
        taken = clock()
        with lock:
            keys = held[0]
        shots.append(Shot(round(taken - start, 2), emu.screenshot(), keys))
        if done.is_set() or cancelled():
            if tail_end is None:
                tail_end = taken + TAIL_FRAMES * FRAME_S
            elif taken >= tail_end or cancelled():
                break
        sleep(max(0.0, every - (clock() - taken)))
    player.join(timeout=5)
    if failed:
        raise failed[0]
    return shots


def where(a: Image.Image, b: Image.Image) -> tuple[float, str]:
    """How much of the picture changed from ``a`` to ``b`` (0..1) and where, in the display's character cells."""
    if a.size != b.size:
        return 1.0, "everywhere"
    diff = ImageChops.difference(a.convert("RGB"), b.convert("RGB"))
    box = diff.getbbox()
    if box is None:
        return 0.0, ""
    histogram = diff.convert("L").histogram()
    fraction = 1 - histogram[0] / (a.width * a.height)
    x0, y0, w, h = DISPLAY if a.size == (320, 240) else (0, 0, a.width, a.height)
    left, top, right, bottom = box[0] - x0, box[1] - y0, box[2] - x0 - 1, box[3] - y0 - 1
    if right < 0 or bottom < 0 or left >= w or top >= h:
        return fraction, "the border"
    c0, c1 = max(0, left) // 8, min(w - 1, right) // 8
    r0, r1 = max(0, top) // 8, min(h - 1, bottom) // 8
    rows = f"row {r0}" if r0 == r1 else f"rows {r0}-{r1}"
    cols = f"column {c0}" if c0 == c1 else f"columns {c0}-{c1}"
    return fraction, f"{rows}, {cols}"


def _keys(keys: tuple[str, ...]) -> str:
    return "+".join(keys) if keys else "-"


def describe(shots: list[Shot], steps: list[Step], report: str | None) -> str:
    """The timeline as text, for the agent."""
    if not shots:
        return "No frames were captured."
    span = shots[-1].t
    every = (span / (len(shots) - 1)) if len(shots) > 1 else 0
    out = [f"Play-tested for {span:.1f} s: {len(shots)} frames, one every {every:.2f} s, while playing: "
           + "; ".join(s.text for s in steps) + "."]
    lines, changed, quiet_from = [], 0, None
    for prev, shot in zip(shots, shots[1:]):
        fraction, place = where(prev.image, shot.image)
        if fraction == 0:
            quiet_from = quiet_from if quiet_from is not None else shot
            quiet_to = shot
            continue
        if quiet_from is not None:
            lines.append(_quiet(quiet_from, quiet_to))
            quiet_from = None
        changed += 1
        lines.append(f"{shot.t:5.1f}s  {_keys(shot.keys):<16} {100 * fraction:4.1f}% changed: {place}")
    if quiet_from is not None:
        lines.append(_quiet(quiet_from, quiet_to))
    out.append(f"The screen changed between {changed} of {len(shots) - 1} pairs of frames.")
    if changed == 0:
        out.append("WARNING: the screen never changed. The program may be frozen, waiting for other keys, not "
                   "reading the keyboard, or not running at all.")
    held = [s for s in shots if s.keys]
    if held and changed and all(where(a.image, b.image)[0] == 0 for a, b in zip(shots, shots[1:]) if b.keys):
        out.append("WARNING: nothing changed while keys were held: the keys may not be read.")
    out.append("A BASIC report appeared, so the program stopped: " + report if report else
               "No BASIC report: the program was still running at the end.")
    out.append("")
    out.append("  time  keys held        change since the previous frame (cells of the 32 x 24 display)")
    if len(lines) > 120:
        lines = lines[:60] + [f"  ... {len(lines) - 110} lines left out ..."] + lines[-50:]
    out.extend(lines)
    return "\n".join(out)


def _quiet(first: Shot, last: Shot) -> str:
    span = f"{first.t:5.1f}s" if first is last else f"{first.t:5.1f}s-{last.t:.1f}s"
    keys = _keys(first.keys) if first.keys == last.keys else "(various)"
    return f"{span}  {keys:<16} no change"


def pick(shots: list[Shot], count: int = STRIP) -> list[Shot]:
    """Up to ``count`` frames spread evenly from first to last."""
    if len(shots) <= count:
        return list(shots)
    return [shots[round(i * (len(shots) - 1) / (count - 1))] for i in range(count)]


def filmstrip(shots: list[Shot], count: int = STRIP, scale: float = 1.0) -> bytes:
    """A grid of up to ``count`` frames, each labelled with its time and the keys held, as a PNG; each frame
    at ``scale`` of its size (what the model sees costs tokens by area: half the size is a quarter of them)."""
    chosen = pick(shots, max(2, count))
    scale = min(1.0, max(0.25, scale))
    if scale < 1.0:
        size = (max(1, round(chosen[0].image.width * scale)), max(1, round(chosen[0].image.height * scale)))
        chosen = [Shot(s.t, s.image.resize(size, Image.NEAREST), s.keys) for s in chosen]
    w, h = chosen[0].image.size
    cols = min(COLUMNS, len(chosen))
    rows = -(-len(chosen) // cols)
    sheet = Image.new("RGB", (cols * w + (cols - 1) * 4, rows * (h + LABEL) + (rows - 1) * 4), (40, 40, 40))
    draw = ImageDraw.Draw(sheet)
    for i, shot in enumerate(chosen):
        x, y = (i % cols) * (w + 4), (i // cols) * (h + LABEL + 4)
        draw.rectangle((x, y, x + w - 1, y + LABEL - 1), fill=(0, 0, 0))
        draw.text((x + 3, y + 2), f"{shot.t:.1f}s  keys: {_keys(shot.keys)}", fill=(255, 255, 0))
        sheet.paste(shot.image.convert("RGB"), (x, y + LABEL))
    buf = io.BytesIO()
    sheet.save(buf, "PNG")
    return buf.getvalue()


def gif(shots: list[Shot]) -> bytes:
    """Every frame as an animated GIF, at the speed it was recorded, for the page."""
    images = [s.image.convert("RGB").quantize(colors=16) for s in shots]
    durations = [max(20, round(1000 * (b.t - a.t))) for a, b in zip(shots, shots[1:])] + [1000]
    buf = io.BytesIO()
    images[0].save(buf, "GIF", save_all=True, append_images=images[1:], duration=durations, loop=0, optimize=True)
    return buf.getvalue()
