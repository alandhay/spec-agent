"""The coding agent: one conversation with Claude, with the workbench as its tools.

The agent runs through the Claude Agent SDK (which drives the installed Claude
Code, so it uses that login). It has no shell: it can read files, write inside
programs/, and use the emulator tools below. Everything it says and does is
appended to ``Session.events`` for the web page to show.
"""

from __future__ import annotations

import asyncio
import base64
import itertools
import os
import shlex
import shutil
import sys
import threading
import time
import warnings
from pathlib import Path
from typing import Any, Callable

from claude_agent_sdk import (
    AgentDefinition,
    AssistantMessage,
    CanUseToolShadowedWarning,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    HookMatcher,
    PermissionResultAllow,
    PermissionResultDeny,
    ResultMessage,
    StreamEvent,
    TextBlock,
    ThinkingBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
    create_sdk_mcp_server,
    tool,
)

from specbot.errors import SpecbotError

from . import credits, debugger, sandbox, settings
from .prompts import resolve, sections, strip_markers, without_sections
from .bench import Bench, BenchError
from .memory import Memory

HERE = Path(__file__).resolve().parent
LEAD_SOURCE = (HERE / "prompt.md").read_text(encoding="utf-8")                 # the lead
CODER_SOURCE = strip_markers((HERE / "coder.md").read_text(encoding="utf-8"))  # its specialist
FLAGS = ("BRIEF_ONCE", "LEAD_SMALL_JOBS", "TEXT_FIRST", "SLIM_PROMPTS")      # settings that choose a prompt's wording
# With SLIM_PROMPTS, these parts of the Spectrum reference leave the coder's prompt for the reference tool.
ON_REQUEST = {"the machine": "The machine", "machine code": "Machine-code practice"}


def flags() -> set[str]:
    """The prompt variants turned on (specdev/settings.py): the names of the prompts' ``when`` blocks."""
    return {name for name in FLAGS if getattr(settings, name, False)}


def lead_prompt() -> str:
    return resolve(LEAD_SOURCE, flags())


def coder_prompt() -> str:
    text = resolve(CODER_SOURCE, flags())
    if "SLIM_PROMPTS" in flags():
        text = without_sections(text, set(ON_REQUEST.values()))
    return text


def reference(topic: str) -> str:
    """A part of the Spectrum reference (spectrum.md) by topic, for the coder's reference tool."""
    parts = sections((HERE / "spectrum.md").read_text(encoding="utf-8"))
    heading = ON_REQUEST.get(topic.strip().lower()) or next(
        (h for h in parts if h.lower() == topic.strip().lower()), None)
    if heading not in parts:
        return f"No such part. Topics: {', '.join(ON_REQUEST)} (and the parts already in your instructions)."
    return parts[heading]


PROMPT, CODER_PROMPT = resolve(LEAD_SOURCE), resolve(CODER_SOURCE)   # as they are with every setting off
CODER = "spectrum-coder"
SERVER = "spectrum"
FILE_TOOLS = ["Read", "Write", "Edit", "Glob", "Grep"]
SUBAGENT_TOOL = "Agent"            # how the lead calls the coder
EMULATOR_TOOLS = ["run_program", "read_screen", "screenshot", "press_keys", "play_test", "type_text", "assemble",
                  "debug_program"]
_OPEN = object()
_SLEEP = object()
_CLOSE = object()
_GENERATIONS = itertools.count(1)   # unique across sessions, so a page that changes to another one starts again
LIVE_TAIL = 4000                    # characters of a part-written block sent to the page
# Reasoning, billed as output. On current models any budget means "think as needed" (adaptive), so this is
# on/off: 0 turns thinking off. How hard each agent thinks is settings.LEAD_EFFORT / CODER_EFFORT.
THINKING_TOKENS = int(os.environ.get("SPECDEV_THINKING_TOKENS", "4000"))
EFFORTS = ("low", "medium", "high", "xhigh", "max")

# Intended: only the file tools go through the callback.
warnings.filterwarnings("ignore", category=CanUseToolShadowedWarning)


def coder_tools() -> list[str]:
    """The workbench tools the coder may use (with SLIM_PROMPTS, the reference too)."""
    return EMULATOR_TOOLS + (["reference"] if settings.SLIM_PROMPTS else [])


def _schema(required: list[str], **properties: dict) -> dict:
    return {"type": "object", "properties": properties, "required": required}


def models() -> tuple[str | None, str | None]:
    """(the lead's model, the coder's) from the settings. None leaves it to Claude Code: for the lead its own
    model (ANTHROPIC_MODEL hosted), for the coder the lead's. With only the lead's set, the coder keeps the
    model both had before (SPECDEV_MODEL, else ANTHROPIC_MODEL), so moving the lead does not move the coder."""
    both = os.environ.get("SPECDEV_MODEL") or None
    lead = settings.LEAD_MODEL or both
    coder = settings.CODER_MODEL or ((both or os.environ.get("ANTHROPIC_MODEL") or None) if settings.LEAD_MODEL else None)
    return lead, coder


def thinking() -> dict:
    """The thinking options for the agent: off with SPECDEV_THINKING_TOKENS=0, else as before."""
    if THINKING_TOKENS <= 0:
        return {"thinking": {"type": "disabled"}}
    return {"max_thinking_tokens": THINKING_TOKENS}


def effort(value: str) -> str | None:
    return value if value in EFFORTS else None


def make_tools(bench: Bench, memory: Memory | None = None, projects: Any = None) -> list:
    """The workbench as tools. ``projects``, if given, has ``describe(name, summary)`` and
    ``start(name, summary)`` (each returning text for the agent) for the project tools."""
    async def call(fn, *args) -> dict[str, Any]:
        try:
            result = await asyncio.to_thread(fn, *args)
        except (BenchError, SpecbotError) as exc:
            return {"content": [{"type": "text", "text": str(exc)}], "is_error": True}
        def image(png: bytes) -> dict[str, Any]:
            return {"type": "image", "data": base64.b64encode(png).decode(), "mimeType": "image/png"}

        if isinstance(result, bytes):
            return {"content": [image(result)]}
        if isinstance(result, tuple):                   # (text, picture)
            return {"content": [{"type": "text", "text": result[0]}, image(result[1])]}
        return {"content": [{"type": "text", "text": result}]}

    seconds = {"type": "number", "description": "How long to wait for a BASIC report, in seconds."}

    @tool("run_program",
          "Restart the emulator with a program from programs/ (a .bas source file is converted to a tape first and "
          "auto-runs from its first line), wait for its BASIC report, and return the screen text and the report.",
          _schema(["file"],
                  file={"type": "string", "description": "File name inside programs/, e.g. snake.bas"},
                  wait_seconds={**seconds, "default": 60},
                  code={"type": "array", "items": {"type": "string"},
                        "description": 'Machine-code blocks to add to the tape for LOAD "" CODE, each FILE@ADDRESS, '
                                       "e.g. game.bin@32768"}))
    async def run_program(args):
        return await call(bench.run, args["file"], args.get("wait_seconds", 60), args.get("code") or [])

    @tool("read_screen",
          "Return the 24 rows of text on the emulator screen and the BASIC report, if there is one.",
          _schema([], wait_seconds={**seconds, "default": 0}))
    async def read_screen(args):
        return await call(bench.screen_text, args.get("wait_seconds", 0))

    @tool("screenshot", "Return a picture of the emulator screen (colours, graphics, layout).", _schema([]))
    async def screenshot(args):
        return await call(bench.screenshot)

    @tool("press_keys",
          "Press Spectrum keys one after another, then return the screen text. Brings the emulator window to the front.",
          _schema(["keys"],
                  keys={"type": "array", "items": {"type": "string"},
                        "description": 'Key names; join a chord with +, e.g. ["P", "CAPS_SHIFT+SPACE", "ENTER"]'},
                  hold_frames={"type": "integer", "description": "Frames (1/50 s) to hold each key; default 3."}))
    async def press_keys(args):
        return await call(bench.press, args["keys"], args.get("hold_frames"))

    @tool("play_test",
          "Play-test the program that is running (start it first with run_program; for a game, a short wait_seconds): "
          "hold keys by a timed script while the screen is recorded, then return a timeline of what changed where "
          "(character rows and columns) with the keys held at each moment, warnings if the screen never changed or "
          "the program stopped, the screen text at the end, and a filmstrip of up to 12 frames. Use it to check that "
          "a game moves, responds to its keys, scores and ends as it should. At most 30 seconds. Brings the emulator "
          "window to the front.",
          _schema(["script"],
                  script={"type": "string",
                          "description": "Steps separated by ; - 'wait FRAMES', 'hold KEYS FRAMES', 'tap KEYS' "
                                         "(50 frames a second; chords with +). E.g. "
                                         "'wait 25; hold P 40; hold O 40; tap SPACE; wait 50'"},
                  every_frames={"type": "integer", "description": "Frames between captures (default 5: ten a second)"}))
    async def play_test(args):
        return await call(bench.play, args["script"], int(args.get("every_frames") or 5))

    @tool("type_text",
          "Type literal text on the Spectrum keyboard (\\n is ENTER), then return the screen text. "
          "Brings the emulator window to the front.",
          _schema(["text"], text={"type": "string"}))
    async def type_text(args):
        return await call(bench.type_text, args["text"])

    @tool("assemble",
          "Assemble a Z80 source file in programs/ with sjasmplus into a raw .bin beside it.",
          _schema(["file"], file={"type": "string", "description": "File name inside programs/, e.g. game.asm"}))
    async def assemble(args):
        return await call(bench.assemble, args["file"])

    shows = {"type": "array", "items": {"type": "string"},
             "description": 'Values to show at each hit: registers (A, HL, IX, SP, AF\'...), "byte X" or "word X" '
                            "for memory at a label or address, or expressions of these (e.g. \"word ptr+2\", \"HL-DE\")."}

    @tool("debug_program",
          "Run a program like run_program, but with breakpoints in its machine code (Fuse's debugger). At each "
          "breakpoint hit the values asked for are recorded and the program carries on; returns a line per hit, "
          "then the screen and BASIC report. Labels come from the .sym file the assembler wrote. Use it to see "
          "registers and memory inside a routine instead of guessing from the screen.",
          _schema(["file", "breakpoints"],
                  file={"type": "string", "description": "The .bas loader (or a tape) in programs/"},
                  code={"type": "array", "items": {"type": "string"},
                        "description": 'Machine-code blocks for LOAD "" CODE, each FILE@ADDRESS, as for run_program'},
                  breakpoints={"type": "array", "maxItems": 10, "items": {"type": "object", "properties": {
                      "at": {"type": "string", "description": "Label or address of the instruction to stop at, e.g. "
                                                                "\"main_loop\", \"draw+3\", \"0x8010\""},
                      "show": shows,
                      "when": {"type": "string", "description": "Only count hits when this holds, e.g. \"B==3\", "
                                                                  "\"byte lives==0\""},
                      "times": {"type": "integer", "description": "Hits to record (default 5, at most 50)"},
                      "write": {"type": "boolean", "description": "Instead stop when the program writes to this "
                                                                  "address (a watch)"}},
                      "required": ["at"]}},
                  wait_seconds={**seconds, "default": 30}))
    async def debug_program(args):
        points = [debugger.Breakpoint(at=str(b.get("at", "")), show=[str(s) for s in b.get("show") or []],
                                      when=str(b.get("when") or ""), times=int(b.get("times") or 5),
                                      write=bool(b.get("write"))) for b in args.get("breakpoints") or []]
        return await call(bench.debug, args["file"], points, args.get("wait_seconds", 30), args.get("code") or [])

    tools = [run_program, read_screen, screenshot, press_keys, play_test, type_text, assemble, debug_program]
    if settings.SLIM_PROMPTS:
        @tool("reference",
              "A part of the ZX Spectrum reference that is not in your instructions: \"the machine\" (memory map, "
              "screen and attribute layout, ROM routines, sound, the 128K) or \"machine code\" (sjasmplus, loaders, "
              "calling conventions). Read it before writing machine code or working with the hardware.",
              _schema(["topic"], topic={"type": "string", "enum": list(ON_REQUEST)}))
        async def reference_tool(args):
            return {"content": [{"type": "text", "text": reference(str(args.get("topic", "")))}]}

        tools.append(reference_tool)
    if projects is not None:
        about = {"name": {"type": "string", "description": "A short title, e.g. \"Snake with sound\" (at most 48 characters)"},
                 "summary": {"type": "string", "description": "One or two sentences on what the program is and does, "
                                                              "for the person's project list (at most 300 characters)"}}

        @tool("describe_project",
              "Set this project's title and summary, shown in the person's list of projects. Use it once the program "
              "has taken shape, and again when what it is changes.",
              _schema(["name", "summary"], **about))
        async def describe_project(args):
            return await call(projects.describe, args["name"], args["summary"])

        @tool("new_project",
              "Move the current request to a new project of its own, when the person asks for a different program "
              "from the one this project is about. The request is passed on to the new project as it is; after "
              "calling this, stop without doing anything more here.",
              _schema(["name", "summary"], **about))
        async def new_project(args):
            return await call(projects.start, args["name"], args["summary"])

        tools += [describe_project, new_project]
    if memory is None:
        return tools

    @tool("remember",
          "Keep a short note about this person for future conversations (all their projects): a preference, a goal, "
          "or a lesson worth not learning twice. One fact per note, under 300 characters.",
          _schema(["note"], note={"type": "string"}))
    async def remember(args):
        return await call(memory.add, args["note"])

    @tool("forget", "Remove one of your notes about this person, by its number in the list in your instructions.",
          _schema(["number"], number={"type": "integer"}))
    async def forget(args):
        return await call(memory.forget, int(args["number"]))

    return [*tools, remember, forget]


def claude_cli() -> str:
    """The Claude Code the SDK would run: the copy bundled with it, else the one on the PATH."""
    import claude_agent_sdk

    bundled = Path(claude_agent_sdk.__file__).resolve().parent / "_bundled" / "claude"
    return str(bundled) if bundled.is_file() else shutil.which("claude") or "claude"


OUTSIDE = "Only files inside the programs folder can be used."


def second_program(root: Path, file_path: Any) -> str | None:
    """Why writing ``file_path`` would start a second program in the project (one .bas each), or None."""
    path = Path(str(file_path))
    path = path if path.is_absolute() else root / path
    if path.suffix.lower() != ".bas" or path.exists():
        return None
    others = sorted(p.name for p in root.glob("*") if p.suffix.lower() == ".bas")
    if not others:
        return None
    return (f"This project already has its program, {others[0]}, and a project holds one program. Change "
            f"{others[0]} (or add .asm/.inc files for it); if the person wants a different program, call "
            "new_project and stop.")


def make_guard(root: Path):
    """The checks that keep the file tools inside ``root``: (permission callback, pre-tool hook).

    Both are needed: the callback is what lets Write and Edit go ahead, but it is only
    asked about calls the CLI would otherwise prompt for, and it does not prompt for
    every read. The hook sees every call.
    """
    root = root.resolve()

    def inside(value: Any) -> bool:
        path = Path(str(value))
        path = (path if path.is_absolute() else root / path).resolve()
        return path == root or root in path.parents

    def local(pattern: Any) -> bool:
        pattern = str(pattern or "")
        return not (pattern.startswith(("/", "\\", "~")) or pattern[1:2] == ":" or ".." in pattern)

    def allowed(name: str, args: dict[str, Any]) -> bool:
        if name in ("Read", "Write", "Edit"):
            return inside(args.get("file_path", "")) and Path(str(args.get("file_path", ""))).name != ""
        if name in ("Glob", "Grep"):
            return (inside(args.get("path") or root) and local(args.get("glob"))
                    and (name == "Grep" or local(args.get("pattern"))))
        return False

    def refusal(name: str, args: dict[str, Any]) -> str | None:
        if not allowed(name, args):
            return OUTSIDE
        return second_program(root, args.get("file_path", "")) if name == "Write" else None

    async def guard(name: str, args: dict[str, Any], context: Any):
        if name == SUBAGENT_TOOL:
            return PermissionResultAllow()
        if name not in FILE_TOOLS:
            return PermissionResultDeny(message=f"{name} is not available here.")
        why = refusal(name, args)
        return PermissionResultDeny(message=why) if why else PermissionResultAllow()

    async def hook(data: dict[str, Any], tool_use_id: str | None, context: Any) -> dict[str, Any]:
        why = refusal(data["tool_name"], data.get("tool_input") or {}) if data.get("tool_name") in FILE_TOOLS else None
        if why:
            return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                           "permissionDecisionReason": why}}
        return {}

    return guard, hook


class Session:
    """The conversation, running on its own thread; safe to use from request threads."""

    def __init__(self, bench: Bench, *, gate: Callable[[], str | None] | None = None,
                 on_done: Callable[[dict], None] | None = None,
                 on_event: Callable[[dict], None] | None = None,
                 events: list[dict] | None = None, resume: str | None = None,
                 memory: Memory | None = None,
                 on_result: Callable[[str, str], dict | None] | None = None,
                 projects: Any = None, on_idle: Callable[[], None] | None = None,
                 price: Callable[[dict], float] | None = None,
                 limit: Callable[[], int | None] | None = None) -> None:
        self.bench = bench
        # Cycles (see credits.py): ``price`` gives the cycles some usage costs, {model: {kind: tokens}};
        # ``limit`` is asked as each request starts how many it may use (None: no limit). The request
        # is paused when it reaches them.
        self._price, self._limit = price, limit
        self.spent = 0.0                    # cycles the current request has used so far, as it goes
        self.limit: int | None = None
        self._paused = False
        self._recorded = False              # has the current request been given to on_done?
        self._metered: dict[str, tuple[str, dict]] = {}   # this request's model calls: id -> (model, usage)
        # The SDK's totals in a ResultMessage run on for as long as the agent process does (they are not
        # each request's own): what they were at the end of the last request, to take away.
        self._seen_models: dict[str, dict] = {}
        self._seen_cost = 0.0
        self.memory = memory
        self.projects = projects            # for the project tools (see make_tools)
        self._on_idle = on_idle             # called on the agent thread when a request has finished
        self._on_result = on_result         # (tool name, tool use id) -> more fields for that result's event
        self._tool_names: dict[str, str] = {}
        self._on_event = on_event           # given every event as it happens, to keep the conversation
        self._gate = gate                   # says why a new request may not start, or None
        self._on_done = on_done             # given a record of each finished request (what, tools, cost)
        self._request, self._tools = "", []
        self._calls: dict[str, set] = {"lead": set(), "coder": set()}
        self._roles: dict[str, str] = {}    # model call -> "lead" | "coder", for the tokens by role
        self._contexts: set[str] = set()    # the coder's fresh contexts this request (one per Agent call)
        self._streamed = {"lead": 0, "coder": 0}   # output tokens as the stream's message_delta events give them
        self._live: dict[int, dict] = {}    # what the agent is part-way through saying, by block number
        self._resume = resume               # the agent session to pick up again
        self._answered = False              # has the agent said anything for the current request?
        self._retry = False
        self.events: list[dict] = list(events or [])
        self.generation = next(_GENERATIONS)   # changes when another conversation is opened, so the page starts again
        self.running = False
        self.started: float | None = None
        self._lock = threading.Lock()
        self._changed = threading.Condition(self._lock)
        self.version = 0                    # goes up whenever what snapshot() returns may have changed
        self._client: ClaudeSDKClient | None = None
        self._loop = asyncio.new_event_loop()
        self._queue: asyncio.Queue = asyncio.Queue()
        threading.Thread(target=self._thread, daemon=True, name="specdev-agent").start()

    # -- called from request threads ----------------------------------------

    def _bump(self) -> None:
        """Called with the lock held: wake whoever is waiting in wait_change()."""
        self.version += 1
        self._changed.notify_all()

    def _set_running(self, running: bool) -> None:
        with self._lock:
            self.running = running
            if running:
                self.started = time.time()
            self._bump()

    def wait_change(self, seen: int, timeout: float) -> int:
        """Wait until the version differs from ``seen`` (or ``timeout`` seconds pass); return the version."""
        with self._changed:
            self._changed.wait_for(lambda: self.version != seen, timeout)
            return self.version

    def emit(self, kind: str, **data: Any) -> None:
        with self._lock:
            event = {"n": len(self.events), "kind": kind, "at": time.time(), **data}
            self.events.append(event)
            self._bump()
        if self._on_event:
            self._on_event(event)

    def snapshot(self, generation: int, after: int) -> dict:
        with self._lock:
            start = after if generation == self.generation else 0
            live = [{**block, "text": block["text"][-LIVE_TAIL:]} for _, block in sorted(self._live.items())]
            meter = {"cycles": round(self.spent), "limit": self.limit} if self.running and self._price else None
            return {"generation": self.generation, "events": self.events[start:], "running": self.running,
                    "started": self.started, "busy": self.bench.busy, "live": live, "version": self.version,
                    "meter": meter}

    def send(self, text: str, *, shown: str | None = None, **extra: Any) -> None:
        """Ask the agent for something. ``shown`` is what the page shows when it differs from what the agent is told."""
        shown = text if shown is None else shown
        self.emit("user", text=shown, **extra)
        refusal = self._gate() if self._gate else None
        if refusal:
            return self.emit("error", text=refusal)
        self._set_running(True)
        self._loop.call_soon_threadsafe(self._queue.put_nowait, (text, shown))

    def stop(self) -> None:
        self.bench.cancel()
        if self.running and self._client is not None:
            asyncio.run_coroutine_threadsafe(self._client.interrupt(), self._loop)

    def open(self, events: list[dict], resume: str | None) -> None:
        """Turn to another conversation: its events so far and the agent session that goes with it.

        The events change at once, so a request sent straight after lands in the new conversation;
        the agent process is changed over on the agent thread, before that request is taken up.
        """
        with self._lock:
            self.events = list(events)
            self.generation = next(_GENERATIONS)
            self._bump()
        self._loop.call_soon_threadsafe(self._queue.put_nowait, (_OPEN, resume))

    def close(self) -> None:
        """Stop for good: interrupt any request, let go of the agent process and end the thread."""
        self.stop()
        self._loop.call_soon_threadsafe(self._queue.put_nowait, _CLOSE)

    def sleep(self) -> None:
        """Let go of the agent process; the next message picks the conversation up again."""
        if not self.running:
            self._loop.call_soon_threadsafe(self._queue.put_nowait, _SLEEP)

    # -- the agent thread ---------------------------------------------------

    def _thread(self) -> None:
        asyncio.set_event_loop(self._loop)
        self._loop.run_until_complete(self._main())

    def _launcher(self) -> str:
        """A script that starts Claude Code confined to this person's agent folder and current project.

        It lives in the person's folder, where the confined process cannot change it, and
        gives the process a home of its own, so no one's agent can read another's records.
        """
        home = self.bench.home
        agent_home = home / "agent"
        (agent_home / "tmp").mkdir(parents=True, exist_ok=True)
        cmd = sandbox.command([claude_cli()], write=[agent_home, self.bench.programs],
                              env={"HOME": str(agent_home), "TMPDIR": str(agent_home / "tmp")})
        script = home / "launchers" / f"{self.bench.programs.parent.name}.sh"   # one per project: each confines its own
        script.parent.mkdir(exist_ok=True)
        script.write_text(f'#!/bin/sh\nexec {shlex.join(cmd)} "$@"\n')
        script.chmod(0o755)
        return str(script)

    def _options(self) -> ClaudeAgentOptions:
        server = create_sdk_mcp_server(SERVER, tools=make_tools(self.bench, self.memory, self.projects))
        guard, hook = make_guard(self.bench.programs)
        notes = (self.memory.prompt() if self.memory else
                 "\n\n(There is no memory in this conversation: the remember and forget tools are not available.)")
        lead_model, coder_model = models()
        coder_extra: dict[str, Any] = {}
        if coder_model:
            coder_extra["model"] = coder_model
        if effort(settings.CODER_EFFORT):
            coder_extra["effort"] = effort(settings.CODER_EFFORT)
        return ClaudeAgentOptions(
            system_prompt=lead_prompt() + notes,
            cli_path=self._launcher() if sandbox.enabled() else None,
            model=lead_model,
            cwd=str(self.bench.programs),
            tools=[*FILE_TOOLS, SUBAGENT_TOOL],
            allowed_tools=[f"mcp__{SERVER}"],
            # The lead talks with the person and briefs the coder, which writes, runs and debugs the program;
            # its steps and messages come through too, marked with the lead's call (see _show).
            agents={CODER: AgentDefinition(
                description="Specialist in ZX Spectrum programming (Sinclair BASIC and Z80) who writes, runs, tests "
                            "and debugs programs on the emulator. Give it a complete brief; it reports back.",
                prompt=coder_prompt(),
                tools=[*FILE_TOOLS, *(f"mcp__{SERVER}__{name}" for name in coder_tools())],
                background=False, **coder_extra)},      # the lead waits for its report (in the background its steps never show)
            forward_subagent_text=True,
            # The coder must finish within the lead's turn: run in the background, its report would come in a
            # turn of its own after this request had already been marked finished.
            env={"CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1",
                 **({"ENABLE_PROMPT_CACHING_1H": "1"} if settings.CACHE_1H else {})},
            can_use_tool=guard,
            hooks={"PreToolUse": [HookMatcher(matcher="|".join(FILE_TOOLS), hooks=[hook])]},
            resume=self._resume,
            include_partial_messages=True,
            **thinking(),
            **({"effort": effort(settings.LEAD_EFFORT)} if effort(settings.LEAD_EFFORT) else {}),
            mcp_servers={SERVER: server},
            strict_mcp_config=True,
            setting_sources=[],
        )

    async def _drop_client(self) -> None:
        client, self._client = self._client, None
        self._seen_models, self._seen_cost = {}, 0.0     # a new agent process counts from nothing
        if client is not None:
            try:
                await client.disconnect()
            except Exception:
                pass

    async def _main(self) -> None:
        while True:
            item = await self._queue.get()
            if item is _SLEEP:
                await self._drop_client()
                continue
            if item is _CLOSE:
                await self._drop_client()
                return
            if item[0] is _OPEN:
                await self._drop_client()
                self._resume = item[1]
                continue
            text, self._request = item
            self._set_running(True)
            self._tools, self._answered = [], False
            self._calls = {"lead": set(), "coder": set()}   # the model's replies this request (one per call)
            self._roles, self._contexts, self._streamed = {}, set(), {"lead": 0, "coder": 0}
            self._call_output, self._streaming = {}, None
            self._metered, self._paused, self._recorded = {}, False, False
            with self._lock:
                self.spent = 0.0
                self.limit = self._limit() if self._limit else None
            try:
                for attempt in (1, 2):
                    self._retry = False
                    try:
                        if self._client is None:
                            self.bench.programs.mkdir(parents=True, exist_ok=True)
                            self._client = ClaudeSDKClient(self._options())
                            await self._client.connect()
                        await self._client.query(text)
                        async for message in self._client.receive_response():
                            self._show(message)
                    except Exception as exc:
                        await self._drop_client()
                        if not (attempt == 1 and self._resume and not self._answered):
                            self.emit("error", text=f"{type(exc).__name__}: {exc}")
                            break
                        self._retry = True
                    if not self._retry:
                        break
                    # The saved agent session could not be picked up (its record is not on this
                    # machine): carry on in a fresh one. The files and the chat are still there.
                    await self._drop_client()
                    self._resume = None
            finally:
                self._record_unfinished()
                with self._lock:
                    self.running = False
                    self._live = {}
                    self._bump()
                if self._on_idle:
                    self._on_idle()

    def _show_partial(self, event: dict) -> None:
        """Keep ``_live`` in step with the reply as it is written, so the page can show it growing."""
        kind, index = event.get("type"), event.get("index", 0)
        with self._lock:
            if kind == "message_start":
                self._live = {}
            elif kind == "content_block_start":
                block = event.get("content_block") or {}
                shown = {"text": "text", "thinking": "thinking", "tool_use": "tool"}.get(block.get("type"))
                if shown:
                    self._live[index] = {"kind": shown, "text": "",
                                         "name": (block.get("name") or "").removeprefix(f"mcp__{SERVER}__")}
            elif kind == "content_block_delta" and index in self._live:
                delta = event.get("delta") or {}
                self._live[index]["text"] += delta.get("text") or delta.get("thinking") or delta.get("partial_json") or ""
            else:
                return
            self._bump()

    def _finished(self, kind: str) -> None:
        """A block has arrived whole: its part-written version is no longer needed."""
        with self._lock:
            for index in sorted(self._live):
                if self._live[index]["kind"] == kind:
                    del self._live[index]
                    self._bump()
                    return

    def _show(self, message: Any) -> None:
        if isinstance(message, StreamEvent):
            if (message.event or {}).get("type") == "message_start" and not message.parent_tool_use_id:
                self._streaming = (message.event.get("message") or {}).get("id")
            if (message.event or {}).get("type") == "message_delta":       # a call's final output count
                used = int(((message.event.get("usage") or {}).get("output_tokens")) or 0)
                self._streamed["coder" if message.parent_tool_use_id else "lead"] += used
                if not message.parent_tool_use_id and self._streaming:
                    self._call_output[self._streaming] = used
            if not message.parent_tool_use_id:
                self._show_partial(message.event)
        elif isinstance(message, AssistantMessage):
            self._answered = True
            by = {"within": message.parent_tool_use_id} if message.parent_tool_use_id else {}
            self._calls["coder" if by else "lead"].add(message.message_id or id(message))
            self._roles[message.message_id or str(id(message))] = "coder" if by else "lead"
            if by:
                self._contexts.add(message.parent_tool_use_id)
            self._meter(message)
            for block in message.content:
                if not by:                  # the reply being written is the lead's; the coder's arrive whole
                    self._finished("text" if isinstance(block, TextBlock) else
                                   "thinking" if isinstance(block, ThinkingBlock) else "tool")
                if isinstance(block, TextBlock) and block.text.strip():
                    self.emit("text", text=block.text, **by)
                elif isinstance(block, ThinkingBlock) and block.thinking.strip():
                    self.emit("thinking", text=block.thinking, **by)
                elif isinstance(block, ToolUseBlock):
                    self._tools.append(block.name.removeprefix(f"mcp__{SERVER}__"))
                    self._tool_names[block.id] = block.name.removeprefix(f"mcp__{SERVER}__")
                    self.emit("tool", id=block.id, name=block.name.removeprefix(f"mcp__{SERVER}__"), input=block.input, **by)
        elif isinstance(message, UserMessage) and isinstance(message.content, list):
            for block in message.content:
                if isinstance(block, ToolResultBlock):
                    text, images = _result_parts(block.content)
                    name = self._tool_names.pop(block.tool_use_id, "")
                    extra = (self._on_result(name, block.tool_use_id) if self._on_result else None) or {}
                    self.emit("result", id=block.tool_use_id, text=text, images=images, error=bool(block.is_error), **extra)
        elif isinstance(message, ResultMessage):
            if message.is_error and self._resume and not self._answered and not self._retry:
                self._retry = True          # see _main: try once more without the saved session
                return
            self._resume = message.session_id or self._resume
            self._recorded = True
            used = self._own_usage(message)
            cycles = self._price(used.get("models") or {}) if self._price else None
            record = {"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "request": self._request,
                      "seconds": round(message.duration_ms / 1000, 1), "turns": message.num_turns,
                      "tools": self._tools, "session": self._resume,
                      "failed": bool(message.is_error) and not self._paused, **used,
                      **self._split((used.get("tokens") or {}).get("output"))}
            if self._paused:
                record["paused"] = True
            charged = self._on_done(record) if self._on_done else None
            shown = charged if isinstance(charged, (int, float)) else cycles
            self.emit("done", seconds=round(message.duration_ms / 1000, 1), turns=message.num_turns,
                      cycles=round(shown) if shown is not None else None, paused=self._paused,
                      error=message.is_error and not self._paused,
                      text=(message.result or "") if message.is_error and not self._paused else "")

    def _meter(self, message: AssistantMessage) -> None:
        """Count a model call's tokens as they come, and pause the request at its limit."""
        if not self._price or not isinstance(message.usage, dict):
            return
        key = message.message_id or str(id(message))
        self._metered[key] = (message.model or "", message.usage)       # a call's later messages repeat its usage
        models = self.metered_models()
        with self._lock:
            self.spent = self._price(models)
            self._bump()
        if self.limit is not None and self.spent >= self.limit and not self._paused and self._client is not None:
            self._paused = True
            self.emit("paused", cycles=round(self.spent), limit=self.limit)
            self.bench.cancel()
            asyncio.ensure_future(self._client.interrupt())

    def metered_models(self) -> dict[str, dict]:
        """The current request's tokens so far, {model: {kind: count}}, as the model calls reported them, with
        ``long`` for the part of them in calls whose prompt was long enough to cost more (see _is_long)."""
        models: dict[str, dict] = {}
        for model, usage in self._metered.values():
            into = models.setdefault(model, {})
            for long, short in TOKEN_KINDS.items():
                into[short] = into.get(short, 0) + int(usage.get(long) or 0)
            if _is_long(model, usage):
                dear = into.setdefault("long", {k: 0 for k in TOKEN_KINDS.values()})
                for long, short in TOKEN_KINDS.items():
                    dear[short] += int(usage.get(long) or 0)
        return models

    def _long_part(self, model: str, own: dict) -> dict | None:
        """How much of this request's usage of one model (``own``, from its result) was in long-prompt calls.

        The result has only totals, so this comes from the calls the meter saw. Their prompts are counted
        exactly; a message's own output count is only what there was when the reply began, so the output is
        shared out by each call's final count from the stream, or by what the message said without one."""
        calls = [(key, usage) for key, (name, usage) in getattr(self, "_metered", {}).items() if _same_model(name, model)]
        dear = [(key, usage) for key, usage in calls if _is_long(model, usage)]
        if not dear:
            return None
        final = getattr(self, "_call_output", {})
        output = lambda some: sum(max(final.get(key, 0), int(usage.get("output_tokens") or 0), 1) for key, usage in some)
        part = {short: min(own[short], sum(int(usage.get(long) or 0) for _, usage in dear))
                for long, short in TOKEN_KINDS.items()}
        part["output"] = round(own["output"] * output(dear) / output(calls))
        return part

    def _split(self, output: int | None = None) -> dict:
        """How the request's work divided between the lead and the coder: model calls, tokens by kind (as the
        calls reported them) and the coder's fresh contexts (each one writes its whole prefix to the cache).

        A call's usage as its message reports it has the output counted when the reply began, not when it
        ended; the stream's message_delta events give the final count. With the request's whole ``output``
        (from its result), the lead's is what its stream gave and the coder's the rest."""
        roles: dict[str, dict[str, int]] = {}
        of = getattr(self, "_roles", {})
        for key, (_, usage) in self._metered.items():
            into = roles.setdefault(of.get(key, "lead"), {k: 0 for k in TOKEN_KINDS.values()})
            for long, short in TOKEN_KINDS.items():
                into[short] += int(usage.get(long) or 0)
        streamed = getattr(self, "_streamed", {})
        if streamed.get("lead") and "lead" in roles:
            roles["lead"]["output"] = max(roles["lead"]["output"], streamed["lead"])
        if output is not None and "coder" in roles:
            roles["coder"]["output"] = max(roles["coder"]["output"], output - roles.get("lead", {}).get("output", 0))
        return {"calls": {who: len(ids) for who, ids in self._calls.items()}, "roles": roles,
                "contexts": len(getattr(self, "_contexts", ()))}

    def _record_unfinished(self) -> None:
        """A request that ended without a result (the agent process died, the connection dropped...) still
        used the tokens the meter counted: record it from those, so it is charged like any other."""
        if self._recorded or not self._on_done:
            return
        self._recorded = True
        models = {m: k for m, k in self.metered_models().items() if any(k.values())}
        if not models:
            return
        record = {"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "request": self._request,
                  "seconds": round(time.time() - (self.started or time.time()), 1), "turns": 0,
                  "tools": self._tools, "session": self._resume, "failed": True, "unfinished": True,
                  "cost": 0.0, "models": models,
                  "tokens": {kind: sum(m.get(kind, 0) for m in models.values()) for kind in TOKEN_KINDS.values()},
                  **self._split()}
        try:
            self._on_done(record)
        except Exception as exc:            # never let the accounting stop the agent's thread
            print(f"agent: could not record an unfinished request: {exc}", file=sys.stderr, flush=True)

    def _own_usage(self, message: ResultMessage) -> dict:
        """This request's own usage and cost: the message's running totals less those at the last request's end."""
        totals = _usage(message)
        now = totals.get("models") or {}
        before, cost_before = self._seen_models, self._seen_cost
        self._seen_models, self._seen_cost = now, float(message.total_cost_usd or 0)
        keys = ("cost", *MODEL_TOKEN_KINDS.values())
        if any(now.get(m, {}).get(k, 0) < spent.get(k, 0) for m, spent in before.items() for k in keys):
            before, cost_before = {}, 0.0           # the totals started again: they are this request's alone
        models = {}
        for model, spent in now.items():
            was = before.get(model, {})
            own = {k: round(spent.get(k, 0) - was.get(k, 0), 5) if k == "cost" else spent.get(k, 0) - was.get(k, 0)
                   for k in keys}
            if any(own[k] for k in MODEL_TOKEN_KINDS.values()):
                models[model] = own
                long = self._long_part(model, own)
                if long:
                    own["long"] = long
        out: dict[str, Any] = {"cost": round(max(0.0, float(message.total_cost_usd or 0) - cost_before), 5)}
        if models:
            out["models"] = models
            out["tokens"] = {kind: sum(m[kind] for m in models.values()) for kind in MODEL_TOKEN_KINDS.values()}
        return out


TOKEN_KINDS = {"input_tokens": "input", "cache_read_input_tokens": "cache_read",
               "cache_creation_input_tokens": "cache_write", "output_tokens": "output"}
MODEL_TOKEN_KINDS = {"inputTokens": "input", "cacheReadInputTokens": "cache_read",
                     "cacheCreationInputTokens": "cache_write", "outputTokens": "output"}


def _is_long(model: str, usage: dict) -> bool:
    """Whether a model call's prompt (all of it, cached or not) is over the length its rate card class charges
    more for. Each call is judged by itself, as the vendor does."""
    over = credits.card().long_over(model)
    return over is not None and sum(int(usage.get(k) or 0) for k in TOKEN_KINDS if k != "output_tokens") > over


def _same_model(a: str, b: str) -> bool:
    """A call and the totals may name one model differently: with or without a region, a date or a suffix."""
    a, b = a.lower(), b.lower()
    return bool(a and b) and (a in b or b in a)


def _usage(message: ResultMessage) -> dict:
    """Where a request's cost went: its tokens by kind, and its cost and tokens by model (the coder's included)."""
    out: dict[str, Any] = {}
    tokens = {short: int((message.usage or {}).get(key) or 0) for key, short in TOKEN_KINDS.items()}
    if any(tokens.values()):
        out["tokens"] = tokens
    models = {model: {"cost": round(float(spent.get("costUSD") or 0), 5),
                      **{short: int(spent.get(key) or 0) for key, short in MODEL_TOKEN_KINDS.items()}}
              for model, spent in (message.model_usage or {}).items() if isinstance(spent, dict)}
    if models:
        out["models"] = models
    return out


def _result_parts(content: Any) -> tuple[str, list[str]]:
    if isinstance(content, str):
        return content, []
    text, images = [], []
    for part in content or []:
        if part.get("type") == "text":
            text.append(part.get("text", ""))
        elif part.get("type") == "image":
            source = part.get("source") or {}
            data = source.get("data") or part.get("data")
            if data:
                images.append(f"data:{source.get('media_type') or part.get('mimeType') or 'image/png'};base64,{data}")
    return "\n".join(text), images
