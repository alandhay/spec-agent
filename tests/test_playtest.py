"""Play-testing (specdev/playtest.py, Bench.play): scripts, recording while keys are held, the timeline."""

import io
import threading
import time
from types import SimpleNamespace

import pytest
from PIL import Image, ImageDraw

from specdev import playtest
from specdev.bench import Bench, BenchError


class FakeGame:
    """A 320 x 240 screen with an 8 x 8 player in display row 10 that moves right while P is held."""

    def __init__(self, frozen=False, report=None):
        self.x, self.frozen, self.report = 0, frozen, report
        self.holding: tuple[str, ...] = ()
        self.pressed = []
        self.lock = threading.Lock()

    def press(self, *keys, hold_frames=3):
        self.pressed.append((keys, hold_frames))
        with self.lock:
            self.holding = keys
        time.sleep(hold_frames * 0.02)
        with self.lock:
            self.holding = ()

    def screenshot(self):
        with self.lock:
            if "P" in self.holding and not self.frozen:
                self.x = min(self.x + 8, 240)
        img = Image.new("RGB", (320, 240), (255, 255, 255))
        ImageDraw.Draw(img).rectangle((32 + self.x, 24 + 80, 32 + self.x + 7, 24 + 87), fill=(0, 0, 0))
        return img

    def screen_text(self):
        return [""] * 24

    def wait_for_report(self, timeout_s=0):
        return self.report


def test_parse_reads_steps_and_refuses_bad_ones():
    steps = playtest.parse("wait 25; hold P 40\n tap SPACE ; hold caps_shift+5 10")
    assert [(s.keys, s.frames) for s in steps] == [((), 25), (("P",), 40), (("SPACE",), 3), (("CAPS_SHIFT", "5"), 10)]
    assert steps[1].text == "hold P 40"
    for bad, says in [("", "no steps"), ("jump 3", "Cannot read"), ("hold Q", "Cannot read"), ("hold FOO 5", "unknown"),
                      ("wait 0", "at least one"), ("wait 1501", "at most 1500"), ("tap P;" * 201, "At most 200")]:
        with pytest.raises(playtest.PlayError, match=says):
            playtest.parse(bad)


def test_interval_grows_for_long_scripts():
    assert playtest.interval_frames(playtest.parse("wait 50"), 5) == 5
    assert playtest.interval_frames(playtest.parse("wait 50"), 1) == 2
    assert playtest.interval_frames(playtest.parse("wait 1500"), 5) == 11      # (1500 + 25) / 150 frames kept


def test_where_names_the_cells_that_changed():
    a = FakeGame().screenshot()
    game = FakeGame()
    game.x = 16
    fraction, place = playtest.where(a, game.screenshot())
    assert 0 < fraction < 0.01 and place == "row 10, columns 0-2"
    assert playtest.where(a, a) == (0.0, "")
    border = a.copy()
    border.putpixel((2, 2), (0, 0, 255))
    assert playtest.where(a, border)[1] == "the border"


def test_record_and_describe_a_game_that_moves():
    game = FakeGame()
    steps = playtest.parse("wait 10; hold P 15; wait 10")
    shots = playtest.record(game, steps, every_frames=2)
    assert game.pressed == [(("P",), 15)]
    assert any(s.keys == ("P",) for s in shots) and shots[0].keys == () and shots[-1].keys == ()
    assert shots[-1].t >= (35 + playtest.TAIL_FRAMES) * 0.02 * 0.9
    text = playtest.describe(shots, steps, None)
    assert "wait 10; hold P 15; wait 10" in text and "WARNING" not in text
    assert "No BASIC report" in text and "row 10" in text and "no change" in text
    assert "P " in text                                      # moves are listed with the key held
    sheet = Image.open(io.BytesIO(playtest.filmstrip(shots)))
    assert sheet.width == 4 * 320 + 12 and sheet.height >= 240 + playtest.LABEL
    animation = Image.open(io.BytesIO(playtest.gif(shots)))
    assert animation.format == "GIF" and 1 < animation.n_frames <= len(shots)     # still frames are merged


def test_a_frozen_game_and_a_stopped_one_are_flagged():
    steps = playtest.parse("hold P 10")
    shots = playtest.record(FakeGame(frozen=True), steps, every_frames=2)
    text = playtest.describe(shots, steps, "C Nonsense in BASIC, 40:1")
    assert "WARNING: the screen never changed" in text and "the program stopped: C Nonsense in BASIC" in text


def test_nothing_while_keys_are_held_is_flagged():
    shots = [playtest.Shot(0.0, FakeGame().screenshot(), ()), playtest.Shot(0.1, FakeGame().screenshot(), ("P",))]
    moved = FakeGame()
    moved.x = 40
    shots.append(playtest.Shot(0.2, moved.screenshot(), ()))      # it moved, but only after the key was let go
    text = playtest.describe(shots, playtest.parse("hold P 5"), None)
    assert "WARNING: nothing changed while keys were held" in text


def test_pick_spreads_the_filmstrip_frames():
    shots = [playtest.Shot(i / 10, None, ()) for i in range(40)]
    chosen = playtest.pick(shots, 12)
    assert len(chosen) == 12 and chosen[0] is shots[0] and chosen[-1] is shots[-1]


def test_stop_cuts_a_play_test_short():
    stop = threading.Event()
    threading.Timer(0.2, stop.set).start()
    started = time.monotonic()
    playtest.record(FakeGame(), playtest.parse("wait 25; " * 20), every_frames=2, cancelled=stop.is_set)
    assert time.monotonic() - started < 2.5


def test_bench_play(tmp_path, monkeypatch):
    bench = Bench(tmp_path / "programs", home=tmp_path)
    monkeypatch.setattr(bench, "_window_exists", lambda: False)
    with pytest.raises(BenchError, match="Nothing is running"):
        bench.play("wait 5")
    with pytest.raises(BenchError, match="Cannot read"):
        bench.play("dance")
    bench._emu = FakeGame()
    text, png = bench.play("hold P 10; wait 5", every_frames=2)
    assert text.startswith("Play-tested for") and "The screen at the end:" in text and "report:" in text
    assert png[:4] == b"\x89PNG" and bench.last_gif[:3] == b"GIF" and bench.busy == ""


def test_the_page_keeps_a_play_test_as_an_animation(tmp_path):
    from specdev.workspaces import Desk

    desk = SimpleNamespace(bench=SimpleNamespace(last_gif=b"GIF89a...", last_png=b"PNG"),
                           project=SimpleNamespace(folder=tmp_path, id="p1"))
    shown = Desk._run_frame(desk, "play_test", "toolu_abcdef")
    assert shown == {"frame": "/api/run-frame?project=p1&id=toolu_abcdef"}
    assert (tmp_path / "runs" / "toolu_abcdef.gif").read_bytes() == b"GIF89a..."
    Desk._run_frame(desk, "run_program", "toolu_ghijkl")
    assert (tmp_path / "runs" / "toolu_ghijkl.png").read_bytes() == b"PNG"
    assert Desk._run_frame(desk, "read_screen", "toolu_mnopqr") is None
