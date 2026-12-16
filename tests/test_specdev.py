"""specdev without an emulator or the agent: memory, the events stream, the sandbox wrapper, the file guard."""

from __future__ import annotations

import asyncio
import json
import sys
import threading
import time
from pathlib import Path

import pytest

pytest.importorskip("claude_agent_sdk")

from specdev import sandbox  # noqa: E402
from specdev.agent import FILE_TOOLS, Session, make_guard  # noqa: E402
from specdev.bench import Bench  # noqa: E402
from specdev.memory import MAX_CHARS, MAX_NOTES, Memory  # noqa: E402
from specdev.server import event_frames  # noqa: E402

# -- memory ---------------------------------------------------------------------


def test_memory_keeps_notes_across_instances(tmp_path):
    path = tmp_path / "memory.json"
    assert Memory(path).add("Likes games with sound") == "Remembered as note 1."
    assert Memory(path).add("  Wants   comments in the code ") == "Remembered as note 2."
    assert [n["text"] for n in Memory(path).notes()] == ["Likes games with sound", "Wants comments in the code"]


def test_memory_refuses_empty_long_duplicate_and_overflow(tmp_path):
    memory = Memory(tmp_path / "memory.json")
    assert "empty" in memory.add("   ")
    assert "too long" in memory.add("x" * (MAX_CHARS + 1))
    memory.add("one")
    assert "already" in memory.add("one")
    for i in range(MAX_NOTES - 1):
        memory.add(f"note {i}")
    assert "full" in memory.add("one too many")
    assert len(memory.notes()) == MAX_NOTES


def test_memory_forget_by_number(tmp_path):
    memory = Memory(tmp_path / "memory.json")
    for text in ("a", "b", "c"):
        memory.add(text)
    assert memory.forget(2) == "Forgot note 2: b"
    assert [n["text"] for n in memory.notes()] == ["a", "c"]
    assert "no note 5" in memory.forget(5)


def test_memory_prompt_lists_notes(tmp_path):
    memory = Memory(tmp_path / "memory.json")
    assert "Nothing yet" in memory.prompt()
    memory.add("Only uses 48K BASIC")
    assert "1. Only uses 48K BASIC" in memory.prompt()


def test_memory_survives_a_damaged_file(tmp_path):
    (tmp_path / "memory.json").write_text("{not json")
    memory = Memory(tmp_path / "memory.json")
    assert memory.notes() == []
    assert memory.add("fresh start") == "Remembered as note 1."


# -- the session's change signal and the events stream ------------------------------


def test_session_wait_change_wakes_on_emit(tmp_path):
    session = Session(Bench(tmp_path / "programs"))
    seen = session.snapshot(1, 0)["version"]
    threading.Timer(0.05, lambda: session.emit("text", text="hello")).start()
    started = time.monotonic()
    assert session.wait_change(seen, 5) != seen
    assert time.monotonic() - started < 2
    assert session.wait_change(session.version, 0.05) == session.version     # nothing new: times out


class FakeSession:
    def __init__(self):
        self.events, self.generation, self.version, self.running = [], 1, 0, False

    def snapshot(self, generation, after):
        start = after if generation == self.generation else 0
        return {"generation": self.generation, "events": self.events[start:], "running": self.running,
                "started": None, "busy": "", "live": [], "version": self.version}

    def wait_change(self, seen, timeout):
        return self.version

    def add(self, kind):
        self.events.append({"n": len(self.events), "kind": kind})
        self.version += 1


class FakeWorkspace:
    def __init__(self):
        self.session, self.listed = FakeSession(), []

    def budget(self):
        return None

    def info(self):
        return {"id": "p1", "name": "Test"}

    def files(self):
        return self.listed

    def desk_states(self):
        return {}


def frames(stream, count):
    return [json.loads(f) if f else None for f in (next(stream) for _ in range(count))]


def test_event_frames_send_only_what_changed():
    ws = FakeWorkspace()
    ws.session.add("user")
    stream = event_frames(ws, 0, 0, idle_s=0, settle_s=0)
    first, quiet = frames(stream, 2)
    assert [e["kind"] for e in first["events"]] == ["user"] and first["generation"] == 1
    assert quiet is None
    ws.session.add("text")
    (second,) = frames(stream, 1)
    assert [e["kind"] for e in second["events"]] == ["text"]
    ws.listed = [{"name": "snake.bas"}]
    (third,) = frames(stream, 1)
    assert third["events"] == [] and third["files"] == [{"name": "snake.bas"}]
    ws.session.running = True
    (fourth,) = frames(stream, 1)
    assert fourth["running"] is True


def test_event_frames_start_again_for_another_project():
    ws = FakeWorkspace()
    ws.session.add("user")
    ws.session.add("text")
    stream = event_frames(ws, 1, 2, idle_s=0, settle_s=0)
    (first,) = frames(stream, 1)
    assert first["events"] == []
    ws.session.events, ws.session.generation = [], 2
    ws.session.add("user")
    (fresh,) = frames(stream, 1)
    assert fresh["generation"] == 2 and [e["n"] for e in fresh["events"]] == [0]
    ws.session.add("done")
    (more,) = frames(stream, 1)
    assert [e["n"] for e in more["events"]] == [1]


# -- the sandbox wrapper ------------------------------------------------------------


def test_sandbox_off_leaves_commands_alone(monkeypatch):
    monkeypatch.delenv("SPECDEV_SANDBOX", raising=False)
    assert sandbox.command(["sjasmplus", "x.asm"], write=["/tmp"]) == ["sjasmplus", "x.asm"]


def test_sandbox_on_wraps_commands(monkeypatch):
    monkeypatch.setattr(sandbox, "enabled", lambda: True)
    cmd = sandbox.command(["fuse-sdl", "--machine", "128"], read=["/roms"], write=["/data/p"], network=False,
                          env={"HOME": "/data/p"})
    assert cmd[:3] == [sys.executable, "-I", str(Path(sandbox.__file__).resolve())]
    assert cmd[3:] == ["--read", "/roms", "--write", "/data/p", "--no-network", "--set", "HOME=/data/p",
                       "--", "fuse-sdl", "--machine", "128"]


def test_sandbox_needs_a_command(capsys):
    assert sandbox.main(["--write", "/tmp"]) == 2
    assert sandbox.main(["--bogus", "--", "true"]) == 2


@pytest.mark.skipif(sys.platform.startswith("linux"), reason="elsewhere than Linux there is no Landlock")
def test_sandbox_fails_closed_without_landlock(capsys):
    assert sandbox.abi() == 0
    assert sandbox.main(["--", "true"]) == 126
    assert "cannot confine" in capsys.readouterr().err


@pytest.mark.skipif(not sys.platform.startswith("linux") or sandbox.abi() < 1, reason="needs Linux with Landlock")
def test_sandbox_confines_on_linux():
    assert sandbox._check() == 0


# -- the guard on the agent's file tools -------------------------------------------------


def decide(root: Path, name: str, args: dict) -> bool:
    guard, hook = make_guard(root)
    allowed = type(asyncio.run(guard(name, args, None))).__name__ == "PermissionResultAllow"
    if name in FILE_TOOLS:              # the hook leaves other tools to the callback
        hooked = asyncio.run(hook({"tool_name": name, "tool_input": args}, None, None))
        assert allowed == (hooked == {}), "the callback and the hook disagree"
    return allowed


def test_guard_keeps_file_tools_in_the_folder(tmp_path):
    root = tmp_path / "programs"
    root.mkdir()
    assert decide(root, "Write", {"file_path": str(root / "snake.bas")})
    assert decide(root, "Read", {"file_path": "snake.bas"})
    assert not decide(root, "Read", {"file_path": str(tmp_path / "account.json")})
    assert not decide(root, "Edit", {"file_path": str(root / ".." / "memory.json")})
    assert decide(root, "Glob", {"pattern": "*.bas"})
    assert not decide(root, "Glob", {"pattern": "../*"})
    assert not decide(root, "Grep", {"pattern": "x", "path": str(tmp_path)})
    assert not decide(root, "Bash", {"command": "ls"})


def test_guard_allows_one_program_per_project(tmp_path):
    root = tmp_path / "programs"
    root.mkdir()
    (root / "snake.bas").write_text("10 PRINT 1\n")
    assert decide(root, "Write", {"file_path": str(root / "snake.bas")})       # the program itself
    assert decide(root, "Write", {"file_path": "snake.asm"})                   # what goes with it
    assert decide(root, "Edit", {"file_path": "snake.bas"})
    assert not decide(root, "Write", {"file_path": str(root / "breakout.bas")})
    assert not decide(root, "Write", {"file_path": "Breakout.BAS"})
    _, hook = make_guard(root)
    why = asyncio.run(hook({"tool_name": "Write", "tool_input": {"file_path": "breakout.bas"}}, None, None))
    assert "new_project" in why["hookSpecificOutput"]["permissionDecisionReason"]


def test_a_second_program_cannot_be_saved_by_hand(local_workspace):
    from specdev import server, settings

    ws, _ = local_workspace
    ws.save_file("snake.bas", "10 PRINT 1\n")
    ws.save_file("snake.bas", "10 PRINT 2\n")
    ws.save_file("sprites.asm", "ret\n")
    with pytest.raises(server.Refused):
        ws.save_file("breakout.bas", "10 PRINT 3\n")


# -- the MCP server and its widget ------------------------------------------------------

from specdev import mcp  # noqa: E402

BASE = "https://example.test/mcp/key"


def rpc(method, params=None, ident=1, ws=None):
    return mcp.handle(ws, {"jsonrpc": "2.0", "id": ident, "method": method, "params": params or {}}, BASE)


def test_mcp_tools_name_the_widget():
    tools = {t["name"]: t for t in rpc("tools/list")["result"]["tools"]}
    assert set(tools) == {"list_projects", "open_project", "new_project", "build", "share", "check"}
    for name in ("build", "check", "open_project"):
        assert tools[name]["_meta"]["ui"]["resourceUri"] == "ui://specdev/spectrum.html"


def test_mcp_widget_is_filled_in_for_this_server():
    contents = rpc("resources/read", {"uri": "ui://specdev/spectrum.html"})["result"]["contents"][0]
    assert contents["mimeType"] == "text/html;profile=mcp-app"
    assert "__BASE__" not in contents["text"] and "__SITE__" not in contents["text"]
    assert f'const BASE = "{BASE}"' in contents["text"]
    assert contents["_meta"]["ui"]["csp"]["connectDomains"] == ["https://example.test"]
    assert "error" in rpc("resources/read", {"uri": "ui://elsewhere"})


def test_mcp_protocol_odds_and_ends():
    assert mcp.handle(None, {"jsonrpc": "2.0", "method": "notifications/initialized"}, BASE) is None
    assert rpc("initialize", {"protocolVersion": "2025-06-18"})["result"]["protocolVersion"] == "2025-06-18"
    assert rpc("nonsense")["error"]["code"] == -32601
    result = rpc("tools/call", {"name": "no_such_tool", "arguments": {}})["result"]
    assert result["isError"] and "no tool called" in result["content"][0]["text"]


# -- project history -------------------------------------------------------------------

from specdev import projects  # noqa: E402
from specdev.projects import Project  # noqa: E402


def test_history_keeps_changed_versions_only(tmp_path):
    project = Project(tmp_path / "p")
    assert project.keep_version("empty") is None                 # nothing to keep yet
    (project.programs / "a.bas").write_text("10 PRINT 1\n")
    (project.programs / "a.tap").write_bytes(b"tape")            # not a source file: not kept
    assert project.keep_version("first")["files"] == ["a.bas"]
    assert project.keep_version("again") is None                 # unchanged
    (project.programs / "a.bas").write_text("10 PRINT 2\n")
    assert project.keep_version("second")["n"] == 2
    assert [v["why"] for v in project.versions()] == ["first", "second"]
    assert project.version_file(1, "a.bas") == (project.programs / "a.bas").read_bytes().replace(b"2", b"1")


def test_history_restore_can_be_undone(tmp_path):
    project = Project(tmp_path / "p")
    (project.programs / "a.bas").write_text("10 PRINT 1\n")
    project.keep_version("one")
    (project.programs / "a.bas").write_text("10 PRINT 2\n")
    (project.programs / "b.asm").write_text("ret\n")
    assert project.restore(1) == ["a.bas", "b.asm"]
    assert (project.programs / "a.bas").read_text() == "10 PRINT 1\n"
    assert not (project.programs / "b.asm").exists()
    before = project.versions()[-1]
    assert before["why"] == "before going back to version 1" and before["files"] == ["a.bas", "b.asm"]
    project.restore(before["n"])
    assert (project.programs / "b.asm").read_text() == "ret\n"
    with pytest.raises(KeyError):
        project.restore(99)


def test_history_drops_the_oldest(tmp_path, monkeypatch):
    monkeypatch.setattr(projects, "MAX_VERSIONS", 3)
    project = Project(tmp_path / "p")
    for i in range(5):
        (project.programs / "a.bas").write_text(f"10 PRINT {i}\n")
        project.keep_version(str(i))
    assert [v["n"] for v in project.versions()] == [3, 4, 5]
    assert sorted(p.name for p in (project.folder / "history").iterdir()) == ["3", "4", "5"]


def test_new_project_reuses_an_empty_one(tmp_path):
    library = projects.Library(tmp_path)
    first = library.current
    assert library.new() is first                                # nothing in it yet: no second empty project
    (first.programs / "a.bas").write_text("10 PRINT 1\n")
    second = library.new()
    assert second is not first and library.current is second
    library.select(first.id)
    assert library.new() is second                               # the empty one already there
    assert {s["id"] for s in library.summaries()} == {first.id, second.id}


class FakeLibraryS3:
    def __init__(self):
        self.uploaded, self.deleted = [], []

    def upload_file(self, path, bucket, key):
        self.uploaded.append(key)

    def delete_objects(self, Bucket, Delete):
        self.deleted += [o["Key"] for o in Delete["Objects"]]


def library_settled():
    for thread in [t for t in threading.enumerate() if t.name == "specdev-library"]:
        thread.join(5)


def test_library_gives_each_program_a_project_of_its_own(tmp_path, monkeypatch):
    s3 = FakeLibraryS3()
    monkeypatch.setattr(projects.Library, "_client", lambda self: s3)
    project = Project(tmp_path / "projects" / "p1")
    for name, text in [("a.bas", "10 REM Lleida map\n20 REM -- the old town\n30 PRINT 1\n"), ("b.bas", "10 PRINT 2\n"),
                       ("lleida_centre.bas", "10 PRINT 3\n")]:
        (project.programs / name).write_text(text)
        (project.programs / name).with_suffix(".tap").write_bytes(b"tape")
    (project.programs / "a.asm").write_text("ret\n")
    (project.programs / "upload-1.jpg").write_bytes(b"jpg")
    project.keep_version("both")
    (project.folder / "chat.jsonl").write_text("{}\n")
    project.meta.update(name="Several things", main="b.bas")
    project.save()

    library = projects.Library(tmp_path, bucket="bucket", prefix="library/me")
    library_settled()
    assert sorted(library.projects) == ["p1", "p1-a", "p1-lleida_centre"]
    kept = library.projects["p1"]
    assert sorted(p.name for p in kept.programs.iterdir()) == ["b.bas", "b.tap", "upload-1.jpg"]
    assert kept.meta["name"] == "B" and kept.meta["main"] == "b.bas"                  # it has the conversation
    assert (kept.folder / "chat.jsonl").is_file()
    assert kept.versions()[-1]["files"] == ["b.bas"]
    a = library.projects["p1-a"]
    assert sorted(p.name for p in a.programs.iterdir()) == ["a.asm", "a.bas", "a.tap"]
    assert a.meta["main"] == "a.bas" and a.meta["summary"] == "Lleida map the old town"
    assert library.projects["p1-lleida_centre"].meta["name"] == "Lleida centre"
    assert "library/me/p1/programs/a.bas" in s3.deleted and "library/me/p1/history/1/a.bas" in s3.deleted
    assert "library/me/p1-a/programs/a.bas" in s3.uploaded
    assert projects.Library(tmp_path).projects.keys() == library.projects.keys()        # nothing more to do


def test_earlier_programs_are_named_after_the_one_they_keep(tmp_path):
    project = Project(tmp_path / "projects" / "p1")
    project.meta.update(name=projects.EARLIER)
    project.save()
    (project.programs / "spirograph.bas").write_text("10 PRINT 1\n")
    (project.programs / "trump.bas").write_text("10 PRINT 2\n")
    import os
    os.utime(project.programs / "spirograph.bas", (1, 1))                             # trump.bas is newer
    library = projects.Library(tmp_path)
    assert library.projects["p1"].meta["name"] == "Trump"
    assert library.projects["p1-spirograph"].meta["name"] == "Spirograph"


def test_projects_are_listed_by_use_with_dates(tmp_path):
    library = projects.Library(tmp_path)
    first = library.current
    (first.programs / "a.bas").write_text("10 PRINT 1\n")
    second = library.new()
    (second.programs / "b.bas").write_text("10 PRINT 2\n")
    assert [s["id"] for s in library.summaries()] == [second.id, first.id]
    time.sleep(0.01)
    library.select(first.id)                                     # opening it counts as using it
    listed = library.summaries()
    assert [s["id"] for s in listed] == [first.id, second.id]
    assert listed[0]["created"] <= listed[0]["updated"] <= listed[0]["used"]


def test_favourites_and_folders(tmp_path):
    library = projects.Library(tmp_path)
    project = library.current
    library.favourite(project.id, True)
    library.add_folder("Games")
    with pytest.raises(ValueError):
        library.add_folder("Games")
    library.move(project.id, "Games")
    with pytest.raises(KeyError):
        library.move(project.id, "Nowhere")
    library.rename_folder("Games", "Arcade")
    again = projects.Library(tmp_path)                           # all of it is kept
    assert again.folders == ["Arcade"]
    assert again.summaries()[0] == {**again.summaries()[0], "favourite": True, "folder": "Arcade"}
    again.delete_folder("Arcade")
    assert again.folders == [] and again.projects[project.id].meta["folder"] == ""


def test_deleting_a_project_keeps_a_copy_and_opens_another(tmp_path):
    library = projects.Library(tmp_path)
    first = library.current
    (first.programs / "a.bas").write_text("10 PRINT 1\n")
    second = library.new()
    (second.programs / "b.bas").write_text("10 PRINT 2\n")
    assert library.delete(first.id) is second                    # not the current one: nothing else changes
    assert (tmp_path / "deleted" / first.id / "programs" / "a.bas").is_file()
    now = library.delete(second.id)                              # the current one: another (here a new) one opens
    assert library.current is now and now.id not in (first.id, second.id) and list(library.projects) == [now.id]


def test_workspace_arranges_projects(local_workspace):
    from specdev import server, settings

    ws, _ = local_workspace
    project = ws.library.current
    ws.folder("new", "  Pictures ")
    ws.move(project.id, "Pictures")
    ws.favourite(project.id, True)
    ws.rename("  Eye  of Sauron ", project.id)
    assert project.meta == {**project.meta, "folder": "Pictures", "favourite": True, "name": "Eye of Sauron"}
    with pytest.raises(server.Refused):
        ws.move(project.id, "Nowhere")
    with pytest.raises(server.Refused):
        ws.folder("new", "Pictures")
    with pytest.raises(server.Refused):
        ws.delete_project("not-a-project")
    ws.delete_project(project.id)
    assert ws.library.current is not project and project.id not in ws.desks and ws.library.current.id in ws.desks


def test_project_summary_is_listed(tmp_path):
    project = Project(tmp_path / "p")
    assert project.summary()["summary"] == ""
    project.meta.update(summary="A snake game.")
    assert project.summary()["summary"] == "A snake game."


@pytest.fixture
def local_workspace(tmp_path, monkeypatch):
    """A workspace on your own machine whose agent records requests instead of answering them."""
    from specdev import server, settings

    monkeypatch.setattr(settings, "DATA", tmp_path)
    monkeypatch.setattr(settings, "POOL", "")
    sent = []
    # Every desk's agent (a hand-off opens another) records what it is asked instead of answering.
    monkeypatch.setattr(Session, "send", lambda self, told, shown=None, **extra: sent.append((told, shown, extra)))
    ws = server.Workspace("local")
    yield ws, sent
    ws.stop_all()


def test_each_request_names_the_project(local_workspace):
    ws, sent = local_workspace
    ws.say("write a snake game", None, "")
    told, shown, _ = sent[-1]
    assert shown == "write a snake game"
    assert '[Current project: "write a snake game" - write a snake game Its files: none yet.]' in told
    assert ws.library.current.meta["summary"] == "write a snake game"


def test_agent_describes_the_project(local_workspace):
    ws, _ = local_workspace
    assert "Snake" in ws.focused.describe("  Snake   with sound ", "A snake game " * 40)
    meta = ws.library.current.meta
    assert meta["name"] == "Snake with sound" and len(meta["summary"]) == 300
    assert ws.info()["summary"] == meta["summary"]


def test_a_different_program_moves_to_a_new_project(local_workspace):
    from specdev.bench import BenchError

    ws, sent = local_workspace
    old, desk = ws.library.current, ws.focused
    with pytest.raises(BenchError):                              # nothing here yet: carry on in this project
        desk.start("Breakout", "A breakout game.")
    desk._idle()
    assert ws.library.current is old
    (old.programs / "snake.bas").write_text("10 PRINT 1\n")
    (old.programs / "upload-1.png").write_bytes(b"png")
    desk.describe("Snake", "A snake game.")
    desk.say("now a breakout game like this", None, "picture", stored="upload-1.png")
    assert "will be started" in desk.start("Breakout", "A breakout game.")
    desk._idle()
    new = ws.library.current                                     # the page was showing it: it follows
    assert new is not old and new.meta["name"] == "Breakout" and new.meta["summary"] == "A breakout game."
    assert (new.programs / "upload-1.png").read_bytes() == b"png"
    assert ws.session is not desk.session and ws.session.events == [] and old.id in ws.desks
    told, shown, extra = sent[-1]
    assert shown == "now a breakout game like this" and extra == {"image": "upload-1.png"}
    assert 'moved here from the project "Snake"' in told and "Its files: none yet" in told
    desk._idle()                                                 # once only
    assert ws.library.current is new and len(sent) == 2


def test_a_hand_off_in_the_background_leaves_the_page_where_it_is(local_workspace):
    ws, sent = local_workspace
    snake = ws.library.current
    (snake.programs / "snake.bas").write_text("10 PRINT 1\n")
    desk = ws.focused
    ws.switch(None)                                              # the person goes to another project
    shown = ws.library.current
    desk.say("now a breakout game", None, "")
    desk.start("Breakout", "A breakout game.")
    desk._idle()
    assert ws.library.current is shown                           # still where they were
    breakout = next(p for p in ws.library.projects.values() if p.meta["name"] == "Breakout")
    assert breakout is not shown and breakout.id in ws.desks and "moved here" in sent[-1][0]


def test_each_project_at_work_has_its_own_desk(local_workspace):
    from specdev import server, settings

    ws, sent = local_workspace
    first, desk = ws.library.current, ws.focused
    (first.programs / "a.bas").write_text("10 PRINT 1\n")
    desk.session.running = True                                  # its agent is busy
    ws.switch(None)                                              # changing project does not stop it
    assert ws.library.current is not first and ws.desks[first.id] is desk
    assert ws.desk_states() == {first.id: "working", ws.library.current.id: "active"}
    assert desk.bench.scratch != ws.focused.bench.scratch       # an emulator each
    desk.session.running = False
    ws.watching = 1
    ws.tidy(time.time() + settings.IDLE_DESK_S + 1)                # idle too long: closed, but not the one shown
    assert list(ws.desks) == [ws.library.current.id]


def test_too_many_desks_close_the_longest_idle(local_workspace, monkeypatch):
    from specdev import server, settings

    monkeypatch.setattr(settings, "MAX_DESKS", 2)
    ws, _ = local_workspace
    ids = []
    for name in ("a", "b", "c"):
        project = ws.library.current
        (project.programs / f"{name}.bas").write_text("10 PRINT 1\n")
        ids.append(project.id)
        ws.switch(None)
    assert len(ws.desks) == 2 and ws.library.current.id in ws.desks and ids[0] not in ws.desks
    for desk in ws.desks.values():
        desk.session.running = True                              # all busy: no room for another
    with pytest.raises(server.Refused):
        ws.switch(ids[0])
    for desk in ws.desks.values():
        desk.session.running = False


# -- share links ------------------------------------------------------------------------

from specdev import share  # noqa: E402


class FakeS3:
    def __init__(self):
        self.objects = {}

    def put_object(self, Bucket, Key, Body, ContentType):
        self.objects[Key] = (Body, ContentType)

    def delete_objects(self, Bucket, Delete):
        for item in Delete["Objects"]:
            self.objects.pop(item["Key"], None)


def test_share_publishes_page_tape_and_source(tmp_path):
    source = tmp_path / "stars.bas"
    source.write_bytes(b"10 PRINT 1\n")
    s3 = FakeS3()
    shares = share.Shares(tmp_path / "shared", "bucket", s3)
    ident = shares.publish(None, "Stars <b>", b"TAPE", source)
    assert len(ident) >= 12
    assert sorted(p.name for p in (tmp_path / "shared").iterdir()) == [f"{ident}.{e}" for e in ("bas", "html", "tap")]
    page = (tmp_path / "shared" / f"{ident}.html").read_text(encoding="utf-8")
    assert "Stars &lt;b&gt;" in page and f'"openUrl": "{ident}.tap"' in page and "../player/jsspeccy.js" in page
    assert s3.objects[f"site/play/{ident}.html"][1].startswith("text/html")
    assert s3.objects[f"site/play/{ident}.tap"][0] == b"TAPE"


def test_share_again_keeps_the_link_and_withdraw_removes_it(tmp_path):
    s3 = FakeS3()
    shares = share.Shares(tmp_path / "shared", "bucket", s3)
    source = tmp_path / "a.bas"
    source.write_bytes(b"10 PRINT 1\n")
    ident = shares.publish(None, "A", b"ONE", source)
    assert shares.publish(ident, "A", b"TWO", None) == ident
    assert (tmp_path / "shared" / f"{ident}.tap").read_bytes() == b"TWO"
    assert not (tmp_path / "shared" / f"{ident}.bas").exists()      # the source was not shared this time
    shares.withdraw(ident)
    assert not any((tmp_path / "shared").iterdir()) and not s3.objects


# -- the admin side -----------------------------------------------------------------------

import datetime  # noqa: E402

from specdev import admin, credits  # noqa: E402
from specdev.server import log_entry, wallet, wallet_of  # noqa: E402

ALICE = "11111111-2222-3333-4444-555555555555"
BOB = "66666666-7777-8888-9999-000000000000"


class FakeCognito:
    def __init__(self):
        self.calls = []

    def get_paginator(self, name):
        users = [{"Username": ALICE, "Enabled": True, "UserStatus": "CONFIRMED",
                  "UserCreateDate": datetime.datetime(2026, 10, 1, tzinfo=datetime.timezone.utc),
                  "Attributes": [{"Name": "sub", "Value": ALICE}, {"Name": "email", "Value": "alice@example.com"}]},
                 {"Username": BOB, "Enabled": True, "UserStatus": "FORCE_CHANGE_PASSWORD",
                  "UserCreateDate": datetime.datetime(2026, 10, 2, tzinfo=datetime.timezone.utc),
                  "Attributes": [{"Name": "sub", "Value": BOB}, {"Name": "email", "Value": "bob@example.com"}]}]
        return type("P", (), {"paginate": lambda self, **kw: [{"Users": users}]})()

    def admin_create_user(self, **kw):
        self.calls.append(("create", kw["Username"]))

    def admin_disable_user(self, **kw):
        self.calls.append(("disable", kw["Username"]))

    def admin_enable_user(self, **kw):
        self.calls.append(("enable", kw["Username"]))


def test_admin_lists_people_with_folders_and_invitations(tmp_path):
    home = tmp_path / ALICE
    home.mkdir()
    admin.seen(home, "alice@example.com")
    log_entry(home, {"request": "a game", "at": "2026-10-18T10:00:00Z", "cost": 0.5, "cycles": 150})
    wallet(home)                                       # opened with the welcome grant
    (home / "projects" / "p1").mkdir(parents=True)
    (tmp_path / "shared").mkdir()                      # not a person
    people = admin.people(tmp_path, admin.Pool("us-east-1_x", FakeCognito()), wallet_of)
    assert [p["id"] for p in people] == [ALICE, BOB]
    alice, bob = people
    assert alice["email"] == "alice@example.com" and alice["requests"] == 1 and alice["projects"] == 1
    assert alice["account"]["balance"] == credits.WELCOME and alice["status"] == "CONFIRMED"
    assert bob["last"] is None and bob["status"] == "FORCE_CHANGE_PASSWORD" and bob["account"] is None


def test_admin_suspend_and_seen(tmp_path):
    home = tmp_path / ALICE
    home.mkdir()
    assert not admin.suspended(home)
    admin.update_person(home, suspended=True)
    assert admin.suspended(home)
    admin.seen(home, "alice@example.com")
    assert admin.person(home)["email"] == "alice@example.com" and admin.suspended(home)


def test_admin_pool_calls(tmp_path):
    cognito = FakeCognito()
    pool = admin.Pool("us-east-1_x", cognito)
    pool.invite("carol@example.com")
    pool.enable(ALICE, False)
    pool.enable(ALICE, True)
    assert cognito.calls == [("create", "carol@example.com"), ("disable", ALICE), ("enable", ALICE)]


def test_admin_requests_through_the_server(tmp_path, monkeypatch):
    from specdev import server, settings

    cognito = FakeCognito()
    monkeypatch.setattr(settings, "DATA", tmp_path)
    monkeypatch.setattr(settings, "POOL", "us-east-1_x")
    monkeypatch.setattr(server, "POOL_ADMIN", admin.Pool("us-east-1_x", cognito))
    monkeypatch.setattr(settings, "ADMINS", {"boss@example.com"})
    me = type("W", (), {"is_admin": True, "email": "boss@example.com", "home": tmp_path / BOB})()
    assert server.Handler._admin(me, "/api/admin/invite", {"email": "carol@example.com"}) == {"invited": "carol@example.com"}
    with pytest.raises(server.Refused):
        server.Handler._admin(me, "/api/admin/invite", {"email": "not an address"})
    granted = server.Handler._admin(me, "/api/admin/grant", {"id": ALICE, "amount": 500})
    assert granted["account"]["balance"] == credits.WELCOME + 500 and granted["account"]["bought"] == 500
    assert admin.log_tail(tmp_path / ALICE)[0] == {**admin.log_tail(tmp_path / ALICE)[0], "grant": 500, "by": "boss@example.com"}
    with pytest.raises(server.Refused):
        server.Handler._admin(me, "/api/admin/grant", {"id": ALICE, "amount": 500000})
    with pytest.raises(server.Refused):
        server.Handler._admin(me, "/api/admin/grant", {"id": ALICE, "amount": 2.5})
    with pytest.raises(server.Refused):
        server.Handler._admin(me, "/api/admin/grant", {"id": "../etc", "amount": 5})
    assert server.Handler._admin(me, "/api/admin/suspend", {"id": ALICE, "suspended": True}) == {"suspended": True}
    assert admin.suspended(tmp_path / ALICE) and ("disable", ALICE) in cognito.calls
    with pytest.raises(server.Refused):
        server.Handler._admin(me, "/api/admin/suspend", {"id": BOB, "suspended": True})      # yourself
    not_admin = type("W", (), {"is_admin": False, "email": "x@example.com", "home": tmp_path / "x"})()
    with pytest.raises(server.Refused):
        server.Handler._admin(not_admin, "/api/admin/invite", {"email": "carol@example.com"})


# -- breakpoints ----------------------------------------------------------------------------

from specdev import debugger  # noqa: E402

LABELS = {"start": 0x8000, "loop": 0x8008, "here": 0x800A, "store": 0x800B}


def test_debugger_reads_sym_files(tmp_path):
    sym = tmp_path / "x.sym"
    sym.write_text("here: EQU 0x0000800A\nstart: EQU 0x00008000\n; a comment\n")
    assert debugger.read_sym(sym) == {"here": 0x800A, "start": 0x8000}
    assert debugger.read_sym(tmp_path / "missing.sym") == {}


def test_debugger_addresses_and_expressions():
    assert debugger.address("here", LABELS) == 0x800A
    assert debugger.address("here+2", LABELS) == 0x800C
    assert debugger.address("0x5C00", LABELS) == 0x5C00 and debugger.address("$5c00", LABELS) == 0x5C00
    assert debugger.address("5C00h", LABELS) == 0x5C00 and debugger.address("23552", LABELS) == 23552
    assert debugger.expression("HL", LABELS) == "z80:hl"
    assert debugger.expression("AF'", LABELS) == "z80:af_"
    assert debugger.expression("byte store", LABELS) == "[32779]"
    assert debugger.expression("word store+1", LABELS) == "([32780]+256*[32781])"
    assert debugger.expression("B==3 && byte 0x5C00>0", LABELS) == "z80:b==3 && [23552]>0"
    for bad in ("nolabel", "system(1)", "HL; exit", "", "byte nowhere"):
        with pytest.raises(debugger.DebugError):
            debugger.expression(bad, LABELS)
    with pytest.raises(debugger.DebugError):
        debugger.address("0x10000", LABELS)


def test_debugger_script_and_report():
    points = [debugger.Breakpoint("here", ["A", "word store"]), debugger.Breakpoint("loop", ["B"], when="B<3", times=2),
              debugger.Breakpoint("store", ["PC"], write=True, times=1)]
    commands, layout = debugger.script(points, LABELS)
    assert "breakpoint 32778 if $h1<5\ncommands 1\nset $h1 $h1+1" in commands
    assert "breakpoint 32776 if $h2<2 && (z80:b<3)" in commands
    assert "breakpoint write 32779 if $h3<1" in commands
    m = debugger.MARK
    printed = "\n".join(hex(v) for v in [m + 2, 0x8008, 2, m + 2, 0x8008, 1, m + 3, 0x8006, 0x8006, m + 1, 0x800A, 42, 1234])
    seen = debugger.report("Fuse says hello\n" + printed, layout, LABELS)
    assert seen.splitlines() == [
        "#2 at loop (0x8008), hit 1: B=2 (0x02)",
        "#2 at loop (0x8008), hit 2: B=1 (0x01)",
        "#3 write to store (0x800b), hit 1, PC=0x8006 (at or just after the writing instruction): PC=32774 (0x8006)",
        "#1 at here (0x800a), hit 1: A=42 (0x2a)  word store=1234 (0x04d2)"]
    assert debugger.report("", layout, LABELS) == "No breakpoint was hit."
    assert debugger.report(hex(m + 1) + "\n0x800a\n1\n0x0", layout, LABELS).endswith("Not hit: #2, #3.")
    with pytest.raises(debugger.DebugError):
        debugger.script([], LABELS)


def test_dashboard_figures(tmp_path):
    now = 1_800_000_000.0                                        # a fixed moment, so days and hours are known
    def stamp(seconds_ago):
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - seconds_ago))
    for person, entries in {ALICE: [(3600, 100, 0.50, "p1"), (3650, 200, 1.50, "p1"), (10 * 86400, 60, 0.25, "p2")],
                            BOB: [(40 * 86400, 30, 2.00, "q1")]}.items():
        home = tmp_path / person
        (home / "projects" / "p1").mkdir(parents=True)
        (home / "projects" / "p1" / "project.json").write_text(json.dumps({"name": "Snake", "cost": 2.0, "updated": now}))
        with open(home / "log.jsonl", "w") as log:
            log.write(json.dumps({"at": stamp(0), "top_up": 5}) + "\n")          # not a request
            for ago, seconds, cost, project in entries:
                log.write(json.dumps({"at": stamp(ago), "request": "x", "seconds": seconds, "cost": cost,
                                      "project": project, "tools": ["run_program"],
                                      "tokens": {"output": 10}}) + "\n")
    d = admin.stats(tmp_path, now=now)
    t = d["totals"]
    assert (t["requests"], t["cost"], t["cost_7"], t["cost_30"]) == (4, 4.25, 2.0, 2.25)
    assert (t["people"], t["active_7"], t["active_30"]) == (2, 1, 1)
    assert t["peak_14"] == 2                                     # Alice's two requests overlapped
    assert d["series"]["cost"][-1] == 2.0 and d["series"]["active"][-1] == 1 and d["series"]["output"][-1] == 20
    assert d["tools"] == {"run_program": 4}
    alice_snake = next(p for p in d["projects"] if p["person"] == ALICE)
    assert alice_snake["requests"] == 2 and alice_snake["cost"] == 2.0


def test_dashboard_time_calls_and_models(tmp_path):
    now = 1_800_000_000.0
    today = time.strftime("%Y-%m-%d", time.gmtime(now))
    earlier = time.strftime("%Y-%m-%d", time.gmtime(now - 20 * 86400))
    (tmp_path / "usage.json").write_text(json.dumps({
        today: {"service": 120, "fuse": 90, "agent": 30, "desks": 100, "fuse_by_person": {ALICE: 90}},
        earlier: {"service": 600, "fuse": 0, "agent": 0, "desks": 0}}))
    home = tmp_path / ALICE
    home.mkdir()
    models = {"global.anthropic.claude-sonnet-5": {"cost": 0.30, "input": 10, "cache_read": 1000, "cache_write": 200, "output": 90},
              "claude-haiku-5-5-20260101": {"cost": 0.01, "input": 5, "cache_read": 0, "cache_write": 0, "output": 5}}
    (home / "log.jsonl").write_text(json.dumps({"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 60)), "request": "x",
                                                "seconds": 30, "cost": 0.31, "models": models,
                                                "calls": {"lead": 3, "coder": 7}}) + "\n")
    d = admin.stats(tmp_path, now=now)
    t = d["totals"]
    assert (t["uptime"], t["uptime_7"], t["fuse"], t["fuse_7"], t["agent_7"]) == (12.0, 2.0, 1.5, 1.5, 0.5)
    assert t["counting_since"] == earlier and d["fuse_by_person"] == {ALICE: 1.5}
    assert d["series"]["service_hours"][-1] == 2.0 and d["weeks"][-1]["fuse"] == 1.5
    assert (t["calls_30"], t["calls_coder_30"]) == (10, 7)
    assert set(d["models"]) == {"Sonnet", "Haiku"}                # grouped by family, whatever the id
    sonnet = d["models"]["Sonnet"]
    assert (sonnet["cost"], sonnet["cost_7"], sonnet["tokens_7"], sonnet["output"]) == (0.30, 0.30, 1300, 90)
    assert d["by_model"]["Haiku"]["cost"][-1] == 0.01 and d["by_model"]["Sonnet"]["tokens"][-1] == 1300


def test_minutes_are_counted(tmp_path, monkeypatch, local_workspace):
    from specdev import server, settings

    ws, _ = local_workspace
    monkeypatch.setattr(server, "USAGE", tmp_path / "usage.json")
    monkeypatch.setitem(server.WORKSPACES, "local", ws)
    ws.watching = 1
    server.count_minute(1_800_000_000.0)
    server.count_minute(1_800_000_060.0)
    day = json.loads((tmp_path / "usage.json").read_text())["2027-01-15"]
    assert (day["service"], day["desks"], day["pages"], day["fuse"]) == (2, 2, 2, 0)   # no emulator started here



def test_the_page_files_are_served_and_deployed():
    from specdev import server

    static = server.STATIC
    page = (static / "index.html").read_text(encoding="utf-8")
    assert '<link rel="stylesheet" href="/app.css">' in page and '<script src="/app.js"></script>' in page
    deploy = (static.parent.parent / "deploy" / "deploy.py").read_text(encoding="utf-8")
    for name in server.PAGE_FILES:
        assert (static / name).is_file() and f'"{name}"' in deploy
