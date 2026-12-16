"""Web front end for the Spectrum coding agent.

    python -m specdev            then open http://127.0.0.1:8766

On your own machine it listens on 127.0.0.1 and there is one person, "local".
Hosted (see deploy/), the environment names a Cognito user pool: every request
must then carry a sign-in token, and each person gets a workbench of their own -
their projects, an emulator and a conversation.

Projects, the library, hand-written programs and uploads are described in
PROJECTS.md, and the cycles people spend in credits.py. What the page shows of the agent
(its messages, status, cycles and
files) arrives on one long response as it changes, as do the emulator's screen and
sound; each is a series of length-prefixed frames.
"""

from __future__ import annotations

import array
import base64
import binascii
import hmac
import json
import os
import queue
import re
import threading
import time
import urllib.parse
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import admin, credits
from . import bench as workbench
from . import mcp
from .agent import Session, second_program
from .backup import Backup
from .memory import Memory
from .share import CONTENT_TYPES, Shares, ensure_player
from .projects import SOURCE_TYPES, UNNAMED, Library

STATIC = Path(__file__).resolve().parent / "static"
DOWNLOADS = (".tap", ".sna", ".z80", ".bin")
IMAGES = {".png": "image/png", ".jpg": "image/jpeg", ".gif": "image/gif", ".webp": "image/webp"}
MAX_BODY = 9 * 1024 * 1024              # a request with an uploaded picture in it
MAX_IMAGE = 6 * 1024 * 1024
COOKIE = "specdev_token"
FRAME_S = 0.1 if workbench.WINDOWS else 0.04     # how often the screen stream looks for a new picture

# Hosted settings; all unset on your own machine.
POOL = os.environ.get("SPECDEV_COGNITO_POOL", "")             # e.g. us-east-1_AbCdEf
CLIENT = os.environ.get("SPECDEV_COGNITO_CLIENT", "")
AUTH_DOMAIN = os.environ.get("SPECDEV_COGNITO_DOMAIN", "")    # e.g. name.auth.us-east-1.amazoncognito.com
BUCKET = os.environ.get("SPECDEV_BUCKET", "") if POOL else ""  # where the library of projects is kept
DATA = Path(os.environ.get("SPECDEV_DATA") or workbench.ROOT / "data")
STARTING_BUDGET = float(os.environ.get("SPECDEV_STARTING_BUDGET", "10"))  # the old dollar budgets (carried over as cycles)
MAX_RUNNING = int(os.environ.get("SPECDEV_MAX_RUNNING", "6"))  # requests being worked on at once
IDLE_S = float(os.environ.get("SPECDEV_IDLE_MINUTES", "30")) * 60
IDLE_DESK_S = float(os.environ.get("SPECDEV_DESK_IDLE_MINUTES", "30")) * 60   # a project left idle this long stops
MAX_DESKS = int(os.environ.get("SPECDEV_MAX_DESKS", "4"))     # projects with their own emulator and agent, per person
MCP_KEY = os.environ.get("SPECDEV_MCP_KEY", "")                # the assistants' way in is /mcp/<this>; unset = none
MCP_USER = os.environ.get("SPECDEV_MCP_USER", "") or "local"  # the person assistants act as
PUBLIC_URL = os.environ.get("SPECDEV_URL", "").rstrip("/")    # how the outside world reaches this server
ACTIVITY = os.environ.get("SPECDEV_ACTIVITY", "")             # touched while in use; the instance stops when it goes stale
# Who may use the admin page (sign-in addresses, comma-separated). On your own machine, you.
ADMINS = {a.strip().lower() for a in os.environ.get("SPECDEV_ADMINS", "").split(",") if a.strip()}
# There is no payment step yet, so a pack "bought" on the page is free. Only admins may add one
# (to try the page) unless this is set, e.g. on a test stack where nobody spends real money.
FREE_PACKS = os.environ.get("SPECDEV_FREE_PACKS", "") == "1"
POOL_ADMIN = admin.Pool(POOL) if POOL else None

RUN_ID = re.compile(r"[A-Za-z0-9_-]{6,80}")       # a tool use id, which names a run's saved frame
SHARES = Shares(DATA / "shared", BUCKET)        # everyone's share links; hosted, served from the bucket
BACKUP = Backup(DATA, BUCKET)                   # everyone's cycles, logs and memory; hosted, copied to the bucket
SHARED_NAME = re.compile(r"[A-Za-z0-9_-]{8,40}\.(html|tap|bas|asm|inc)")
PLAYER_NAME = re.compile(r"[A-Za-z0-9_-]+(/[A-Za-z0-9_-]+)*\.[a-z0-9.]+|COPYING")

# What the agent is told about an uploaded picture, by what the person said it is.
UPLOADS = {
    "listing": "The image is a photo or scan of a program listing. Type it in exactly as a .bas file, keeping its "
               "line numbers (apply the source-format rules: keywords in upper case, variables in lower case), run "
               "it, fix what the emulator rejects, and say plainly which parts you could not read for certain.",
    "picture": "Make a ZX Spectrum line-art version of this picture. Study its main shapes and outlines, then write a "
               "BASIC program that draws them with PLOT, DRAW and CIRCLE on the 256x176 screen. Run it, take a "
               "screenshot, compare it with the original, and refine it until the subject is recognisable.",
}


class Refused(Exception):
    """Something the person asked for cannot be done; the message is for them."""


def read_account(home: Path) -> dict:
    try:
        return json.loads((home / "account.json").read_text())
    except (OSError, ValueError):
        pass
    try:                                # before budgets there was a tally of spending per day
        earlier = json.loads((home / "usage.json").read_text()).values()
    except (OSError, ValueError):
        earlier = []
    return {"granted": STARTING_BUDGET, "spent": round(sum(v for v in earlier if isinstance(v, (int, float))), 4)}


def budget_of(home: Path) -> dict:
    account = read_account(home)
    return {**account, "remaining": round(account["granted"] - account["spent"], 4)}


def wallet(home: Path) -> credits.Wallet:
    """A person's cycles. The first time, what was left of their old dollar budget (if they had one) is carried over."""
    if (home / "ledger.jsonl").exists():
        return credits.Wallet(home)
    old = (home / "account.json").exists() or (home / "usage.json").exists()
    return credits.Wallet(home, carried_usd=budget_of(home)["remaining"] if old else None)


def wallet_of(home: Path) -> dict | None:
    """A person's wallet as the admin page lists it, without opening one for someone who has none yet."""
    return credits.Wallet(home).summary() if (home / "ledger.jsonl").exists() else None


def log_entry(home: Path, entry: dict) -> None:
    """Note a request, a pack bought or a grant in the person's log (what the admin dashboard is worked out from)."""
    with admin.lock_for(home):
        home.mkdir(parents=True, exist_ok=True)
        with open(home / "log.jsonl", "a", encoding="utf-8") as log:
            log.write(json.dumps(entry) + "\n")


def in_use() -> None:
    if ACTIVITY:
        try:
            Path(ACTIVITY).touch()
        except OSError:
            pass


class Desk:
    """One project at work: its own emulator and agent, its conversation and request state.

    A person can have several at once (see Workspace); each carries on with its request
    whether or not the page is showing it.
    """

    def __init__(self, ws: "Workspace", project) -> None:
        self.ws, self.project = ws, project
        self.bench = workbench.Bench(project.programs, home=ws.home, scratch=ws.home / "emulator" / project.id)
        self.session = Session(self.bench, gate=ws._gate, on_done=self._record, on_event=self._keep,
                               events=project.events(), resume=project.meta["session"], memory=ws.memory,
                               on_result=self._run_frame, projects=self, on_idle=self._idle,
                               price=lambda models: credits.card().cycles(models),
                               limit=(lambda: ws.wallet.hold(project.id)) if ws.hosted else None)
        self.edited: set[str] = set()       # files changed by hand since the agent last worked
        self._request: tuple[str, str | None, str] = ("", None, "")   # the last request: text, picture, kind
        self._handoff: dict | None = None   # a new project the agent asked for, started when it stops
        self.active = time.time()           # when it last did, or was asked, anything
        self._load_main()

    @property
    def state(self) -> str:
        return "working" if self.session.running else "active"

    def close(self) -> None:
        """Stop the agent (if it is working) and give back the agent process and the emulator."""
        self.session.close()
        self.bench.close()

    def _run_frame(self, tool: str, tool_id: str) -> dict | None:
        """Keep the screen a run ended on, so the page can show it in its strip of runs (even after a reload)."""
        png = self.bench.last_png if tool in ("run_program", "debug_program") else None
        if not png or not RUN_ID.fullmatch(tool_id):
            return None
        (self.project.folder / "runs").mkdir(exist_ok=True)
        (self.project.folder / "runs" / f"{tool_id}.png").write_bytes(png)
        return {"frame": f"/api/run-frame?project={self.project.id}&id={tool_id}"}

    # -- the agent's project tools (see agent.make_tools) -------------------------

    def describe(self, name: str, summary: str) -> str:
        project = self.project
        name, summary = " ".join(str(name).split())[:48], " ".join(str(summary).split())[:300]
        if not name:
            raise workbench.BenchError("Give the project a name.")
        project.meta.update(name=name, summary=summary, updated=time.time())
        project.save()
        self.ws.library.publish(project)
        return f'The project is now called "{name}".'

    def start(self, name: str, summary: str) -> str:
        if not any(p.suffix.lower() in SOURCE_TYPES for p in self.bench.programs.glob("*")):
            raise workbench.BenchError("This project has no program yet, so carry on here: write the program in this "
                                       "project and use describe_project to name it.")
        self._handoff = {"name": " ".join(str(name).split())[:48] or UNNAMED,
                         "summary": " ".join(str(summary).split())[:300]}
        return (f'A new project, "{self._handoff["name"]}", will be started as soon as you stop, and the request '
                "passed to it. Stop now: say in one short sentence that you are moving this to a new project.")

    def _idle(self) -> None:
        """The agent has stopped (on its thread): if it asked for a new project, start it and pass the request on.

        The new project gets a desk of its own; the page follows it only if it was showing this one.
        """
        self.active = time.time()
        if self.ws.hosted:
            self.ws.wallet.release(self.project.id)       # a request that ended without being charged
        handoff, self._handoff = self._handoff, None
        if handoff is None:
            return
        try:
            ws, old = self.ws, self.project
            focused = ws.library.current is old
            project = ws.library.new(select=focused)
            project.meta.update(name=handoff["name"], summary=handoff["summary"], updated=time.time())
            project.save()
            text, image, kind = self._request
            if image and (old.programs / image).is_file():
                (project.programs / image).write_bytes((old.programs / image).read_bytes())
            desk = ws.desk_for(project)
            desk.say(text, None, kind, stored=image,
                     note=f'[This request was moved here from the project "{old.meta["name"]}": it is for a new '
                          "program, so start it from scratch in this project.]")
        except Exception as exc:
            print(f"projects: could not start the new project: {exc}", file=sys.stderr, flush=True)

    def _keep(self, event: dict) -> None:
        self.project.add_event({k: v for k, v in event.items() if k != "n"})

    def _record(self, request: dict) -> int:
        """A request finished: charge for it, note it in the project, copy the project to the library.

        Returns the cycles it was charged (what the page shows). A request that failed before it
        did anything is not charged.
        """
        project, card = self.project, credits.card()
        self.active = time.time()
        if request.get("unfinished"):     # no result came, so no cost from the SDK: work it out from the card
            request = {**request, "cost": round(card.vendor_usd(request.get("models") or {}), 5)}
        cycles = card.charge(request.get("models") or {})
        entry = {**request, "project": project.id, "card": card.version, "priced": cycles}
        if self.ws.hosted:
            charge = self.ws.wallet.settle(project.id, cycles, {
                "request": " ".join(request["request"].split())[:200], "project": project.id,
                "card": card.version, "cost": request.get("cost", 0)})
            cycles = charge["cycles"]
            if request.get("failed") and not request.get("tools"):
                if self.ws.wallet.refund(charge["id"], why="The request failed before it did anything."):
                    cycles = 0
            entry["charge"] = charge["id"]
            log_entry(self.ws.home, {**entry, "cycles": cycles})
        spent_on = project.meta.get("spent_on") or {}
        for kind, n in credits.spent_on(request.get("tools") or [], cycles).items():
            spent_on[kind] = round(spent_on.get(kind, 0) + n, 2)
        project.meta.update(updated=time.time(), cost=round(project.meta.get("cost", 0) + request.get("cost", 0), 5),
                            cycles=project.meta.get("cycles", 0) + cycles, spent_on=spent_on,
                            session=request.get("session") or project.meta["session"],
                            main=self.bench.last_run or project.meta["main"])
        png = self.bench.view()
        if png:
            (project.folder / "thumb.png").write_bytes(png)
        project.keep_version("after: " + " ".join(request["request"].split())[:80], cycles=cycles)
        project.save()
        self.ws.library.publish(project)
        return cycles

    def _load_main(self) -> None:
        """Put the project's program on the emulator, without holding anything up."""
        main = self.project.meta["main"]
        if main and (self.bench.programs / main).is_file():
            def load() -> None:
                try:
                    self.bench.run(main, 0)
                except Exception:
                    pass                    # it will show when the person runs it
            threading.Thread(target=load, daemon=True, name="specdev-load").start()

    # -- what the person does in the project ------------------------------------------

    def say(self, text: str, image: dict | None, kind: str, *, stored: str | None = None, note: str = "") -> None:
        """Pass a request, perhaps with a picture (sent, or already ``stored`` in the project), to the agent."""
        project, told, extra = self.project, text, {}
        self.active = time.time()
        name = self._store_image(image) if image else stored
        self._request = (text, name, kind)
        if note:
            told += "\n\n" + note
        if name:
            extra["image"] = name
            told += (f"\n\n[The person attached a picture: {name}, in your working folder. Use Read on it to see it.]"
                     f"\n{UPLOADS.get(kind, '')}")
        if self.edited:
            told += (f"\n\n[Since your last turn the person changed these files by hand: {', '.join(sorted(self.edited))}. "
                     "Read them again before changing them.]")
            self.edited.clear()
        if project.meta["name"] == UNNAMED:
            label = text or {"listing": "Program from a listing", "picture": "Picture to draw"}.get(kind, "Picture")
            project.meta["name"] = " ".join(label.split())[:48]
        if not project.meta.get("summary"):
            project.meta["summary"] = " ".join((text or project.meta["name"]).split())[:300]
        project.save()
        sources = sorted(p.name for p in self.bench.programs.glob("*") if p.suffix.lower() in SOURCE_TYPES)
        told += (f'\n\n[Current project: "{project.meta["name"]}" - {project.meta["summary"]} '
                 f'Its files: {", ".join(sources) or "none yet"}.]')
        self.session.send(told, shown=text, **extra)

    def _store_image(self, image: dict) -> str:
        suffix = {mime: ext for ext, mime in IMAGES.items()}.get(image.get("type"))
        try:
            data = base64.b64decode(image.get("data") or "", validate=True)
        except (binascii.Error, ValueError):
            data = b""
        if not suffix or not data:
            raise Refused("That is not a picture this can use: send a PNG, JPEG, GIF or WebP image.")
        if len(data) > MAX_IMAGE:
            raise Refused("That picture is too big (6 MB at most).")
        programs = self.bench.programs
        name = f"upload-{len(list(programs.glob('upload-*'))) + 1}{suffix}"
        (programs / name).write_bytes(data)
        return name

    def save_file(self, name: str, text: str) -> None:
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,40}\.(bas|asm|inc)", name):
            raise Refused("Name the file with letters, digits, - or _ and end it .bas, .asm or .inc.")
        if self.session.running:
            raise Refused("The agent is working on this project. Stop it, or wait, before saving your own changes.")
        if second_program(self.bench.programs, name):
            raise Refused("This project already has its program. Start a new project for another one.")
        self.active = time.time()
        (self.bench.programs / name).write_text(text.replace("\r\n", "\n"), encoding="utf-8", newline="\n")
        self.edited.add(name)
        project = self.project
        project.meta["updated"] = time.time()
        project.keep_version(f"{name} saved by hand")
        project.save()
        self.ws.library.publish(project)

    def restore(self, n: int) -> list[str]:
        """Put an earlier version of the project's programs back; the agent is told on its next turn."""
        if self.session.running:
            raise Refused("The agent is working on this project. Stop it, or wait, before going back to a version.")
        project = self.project
        try:
            changed = project.restore(n)
        except KeyError:
            raise Refused("That version is not kept any more.") from None
        self.edited.update(changed)
        project.meta["updated"] = time.time()
        project.save()
        self.ws.library.publish(project)
        return changed

    def run_file(self, name: str) -> str:
        if self.session.running:
            raise Refused("The agent is using the emulator. Stop it, or wait for it to finish.")
        self.active = time.time()
        screen = self.bench.run(name, 3)         # long enough to see a quick program finish
        project = self.project
        project.meta["main"] = name
        png = self.bench.view()
        if png and not (project.folder / "thumb.png").is_file():    # a project split off from another has none yet
            (project.folder / "thumb.png").write_bytes(png)
        project.save()
        self.ws.library.publish(project)
        return screen

    def share(self) -> str:
        """Put the project's program up at a link anyone can open; return the link's path."""
        project = self.project
        main = project.meta.get("main")
        source = self.bench.programs / main if main else None
        tape = source.with_suffix(".tap") if source and source.suffix.lower() != ".tap" else source
        if not tape or not tape.is_file():
            raise Refused("Run the program first: the link shares the program as it was last run.")
        cycles = project.meta.get("cycles", 0)
        story = {"cycles": cycles, "size": credits.size_of(cycles), "steps": len(project.versions())}
        project.meta["share"] = SHARES.publish(project.meta.get("share"), project.meta["name"], tape.read_bytes(),
                                               source if source.suffix.lower() in SOURCE_TYPES and source.is_file() else None,
                                               story)
        project.save()
        self.ws.library.publish(project)
        return f"/play/{project.meta['share']}.html"

    def unshare(self) -> None:
        project = self.project
        if project.meta.get("share"):
            SHARES.withdraw(project.meta.pop("share"))
            project.save()
            self.ws.library.publish(project)

    def files(self) -> list[dict]:
        files = [p for p in self.bench.programs.glob("*")
                 if p.is_file() and p.suffix.lower() in SOURCE_TYPES + DOWNLOADS]
        files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        return [{"name": p.name, "modified": p.stat().st_mtime, "size": p.stat().st_size,
                 "source": p.suffix.lower() in SOURCE_TYPES} for p in files]


class Workspace:
    """One person's workbench: their projects, and a desk (emulator and agent) for each project at work.

    The project the page shows is the current one (in focus); its desk stays while the page is
    open. Every other desk carries on with its request and is closed after IDLE_DESK_S without
    anything to do, or when the person stops it. At most MAX_DESKS are open at once.
    """

    def __init__(self, user: str) -> None:
        self.hosted = bool(POOL)
        self.home = DATA / (user if POOL else "local")
        self.home.mkdir(parents=True, exist_ok=True)
        self.library = Library(self.home, BUCKET, f"library/{user}")
        self.memory = Memory(self.home / "memory.json")
        self.desks: dict[str, Desk] = {}
        self._desks_lock = threading.RLock()
        self.watching = 0                   # pages following this workbench (open event streams)
        self.active = time.time()
        self.asleep = False
        self.email = ""                     # hosted: the sign-in address, from the token
        self._cpu: tuple[float, float] | None = None
        self.wallet = wallet(self.home) if self.hosted else None
        self._daily = ""                    # the day today's free cycles were given
        self.desk_for(self.library.current)

    # -- desks ---------------------------------------------------------------------

    def desk_for(self, project) -> Desk:
        """The project's desk, opened if need be (closing the longest-idle other one when there are too many)."""
        with self._desks_lock:
            desk = self.desks.get(project.id)
            if desk is not None:
                return desk
            idle = sorted((d for d in self.desks.values() if not d.session.running and d.project is not self.library.current
                           and d.project is not project), key=lambda d: d.active)
            while len(self.desks) >= MAX_DESKS and idle:
                self.stop_desk(idle.pop(0).project.id)
            if len(self.desks) >= MAX_DESKS:
                raise Refused(f"{MAX_DESKS} projects are working at once already. Stop one, or wait for one to finish.")
            desk = self.desks[project.id] = Desk(self, project)
            return desk

    @property
    def focused(self) -> Desk:
        return self.desk_for(self.library.current)

    def stop_desk(self, project_id: str) -> None:
        """Close a project's desk: its agent stops and its emulator and agent process are given back."""
        with self._desks_lock:
            desk = self.desks.pop(project_id, None)
        if desk is not None:
            desk.close()

    def desk_states(self) -> dict[str, str]:
        """For the project list: {project id: "working" | "active"} for each project with a desk open."""
        with self._desks_lock:
            return {pid: desk.state for pid, desk in self.desks.items()}

    def tidy(self, now: float) -> None:
        """Close the desks that have been idle too long (called every minute)."""
        for desk in list(self.desks.values()):
            focused = desk.project is self.library.current
            if desk.session.running or now - desk.active < IDLE_DESK_S:
                continue
            if not focused:
                self.stop_desk(desk.project.id)
            elif not self.watching and not self.asleep and now - self.active > IDLE_S:
                self.asleep = True          # no page open: the current desk lets go of its processes too
                desk.session.sleep()
                desk.bench.close()

    def stop_all(self) -> None:
        for project_id in list(self.desks):
            self.stop_desk(project_id)

    # The current project's desk, for the requests that act on what the page shows.
    bench = property(lambda self: self.focused.bench)
    session = property(lambda self: self.focused.session)
    edited = property(lambda self: self.focused.edited)

    def say(self, text: str, image: dict | None, kind: str) -> None:
        self.focused.say(text, image, kind)

    def save_file(self, name: str, text: str) -> None:
        self.focused.save_file(name, text)

    def restore(self, n: int) -> list[str]:
        return self.focused.restore(n)

    def run_file(self, name: str) -> str:
        return self.focused.run_file(name)

    def share(self) -> str:
        return self.focused.share()

    def unshare(self) -> None:
        self.focused.unshare()

    def files(self) -> list[dict]:
        return self.focused.files()

    # -- spending -----------------------------------------------------------
    # Hosted, each person has a wallet of cycles (credits.py): ledger.jsonl holds every grant,
    # pack bought, charge and refund; log.jsonl every request with its tokens and cost.

    def budget(self) -> dict | None:
        """This person's cycles, for the page; None where there are none (your own machine)."""
        if not self.hosted:
            return None
        today = time.strftime("%Y-%m-%d", time.gmtime())
        if self._daily != today:
            self._daily = today
            self.wallet.daily()
        return {**self.wallet.summary(), "buy": self.can_buy}

    @property
    def is_admin(self) -> bool:
        return not self.hosted or self.email.lower() in ADMINS

    @property
    def can_buy(self) -> bool:
        """May this person add a pack from the page? Not without a payment step, except admins and FREE_PACKS."""
        return FREE_PACKS or self.is_admin

    def top_up(self, pack: str) -> None:
        # In a real service this is the moment to take the payment, and to add the cycles
        # only once it has gone through. There is no payment yet, so only can_buy people get here.
        if not self.can_buy:
            raise Refused("Cycles are not on sale yet. Ask the workbench's admin for more.")
        grant = self.wallet.buy(pack)
        log_entry(self.home, {"at": credits.stamp(), "top_up": credits.PACKS[pack]["price"], "pack": pack,
                              "cycles": grant["cycles"]})

    def _gate(self) -> str | None:
        budget = self.budget()
        if budget and budget["available"] < 1:
            return ("You have no cycles left." if not budget["held"] else
                    "Your other projects at work are holding the rest of your cycles.") + (
                       " Add a cassette of cycles to carry on." if self.can_buy else " Ask the workbench's admin for more.")
        if running_requests() >= MAX_RUNNING:
            return "The workbench is busy with other requests. Try again in a minute."
        return None

    # -- projects ------------------------------------------------------------------

    def _project(self, project_id: str | None):
        """A project of this person's by its id (the current one for None)."""
        if project_id is None:
            return self.library.current
        project = self.library.projects.get(str(project_id))
        if project is None:
            raise Refused("That project is not in your library.")
        return project

    def rename(self, name: str, project_id: str | None = None) -> None:
        name = " ".join(str(name).split())[:48]
        if not name:
            raise Refused("Give the project a name.")
        project = self._project(project_id)
        project.meta.update(name=name, updated=time.time())
        project.save()
        self.library.publish(project)

    def switch(self, project_id: str | None) -> None:
        """Make another project (or, with None, a new one) the current one. The one it leaves carries on."""
        if project_id is not None and project_id not in self.library.projects:
            raise Refused("That project is not in your library.")
        project = self.library.new() if project_id is None else self.library.select(project_id)
        self.desk_for(project)

    # -- arranging projects: favourites, folders, deleting (the project browser) ----------

    def favourite(self, project_id: str, on: bool) -> None:
        self.library.favourite(self._project(project_id).id, on)

    def move(self, project_id: str, folder: str) -> None:
        try:
            self.library.move(self._project(project_id).id, str(folder))
        except KeyError:
            raise Refused("There is no such folder.") from None

    def folder(self, action: str, name: str, to: str = "") -> None:
        name, to = " ".join(str(name).split())[:40], " ".join(str(to).split())[:40]
        if not name or (action == "rename" and not to):
            raise Refused("Give the folder a name.")
        try:
            if action == "new":
                self.library.add_folder(name)
            elif action == "rename":
                self.library.rename_folder(name, to)
            else:
                self.library.delete_folder(name)
        except KeyError:
            raise Refused("There is no such folder.") from None
        except ValueError as exc:
            raise Refused(str(exc)) from None

    def delete_project(self, project_id: str) -> None:
        """Delete a project (kept in deleted/ for an administrator); its desk closes and its share link goes."""
        project = self._project(project_id)
        desk = self.desks.get(project.id)
        if desk is not None and desk.session.running:
            raise Refused("The agent is working on this project. Stop it, or wait, before deleting it.")
        self.stop_desk(project.id)
        if project.meta.get("share"):
            SHARES.withdraw(project.meta["share"])
        self.desk_for(self.library.delete(project.id))

    def info(self) -> dict:
        project = self.library.current
        shared = project.meta.get("share")
        cycles = project.meta.get("cycles", 0)
        return {"id": project.id, "name": project.meta["name"], "summary": project.meta.get("summary") or "",
                "share": f"/play/{shared}.html" if shared else None,
                "admin": self.is_admin, "email": self.email,
                "cycles": cycles, "size": credits.size_of(cycles), "spent_on": project.meta.get("spent_on") or {}}

    def stats(self) -> dict:
        """How hard the machine and this person's emulator are working (Linux; little is known elsewhere)."""
        out: dict = {"sessions": len(WORKSPACES), "working": running_requests(), "desks": len(self.desks)}
        try:
            memory = dict(line.split(":") for line in Path("/proc/meminfo").read_text().splitlines())
            total, free = (int(memory[k].split()[0]) / 1024 for k in ("MemTotal", "MemAvailable"))
            out.update(memory_used_mb=round(total - free), memory_total_mb=round(total),
                       load=float(Path("/proc/loadavg").read_text().split()[0]), cores=os.cpu_count())
            pid = self.bench.emulator_pid
            if pid:
                fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
                ticks, now = (int(fields[11]) + int(fields[12])) / os.sysconf("SC_CLK_TCK"), time.monotonic()
                if self._cpu and now > self._cpu[1]:
                    out["emulator_cpu"] = round(100 * max(0.0, ticks - self._cpu[0]) / (now - self._cpu[1]), 1)
                self._cpu = (ticks, now)
                out["emulator_mb"] = round(int(fields[21]) * os.sysconf("SC_PAGE_SIZE") / 1048576, 1)
        except (OSError, ValueError, KeyError, IndexError, AttributeError):
            pass
        return out


def running_requests() -> int:
    """Requests being worked on now, by everyone's desks."""
    return sum(desk.session.running for ws in list(WORKSPACES.values()) for desk in list(ws.desks.values()))


def event_frames(ws: Workspace, generation: int, after: int, idle_s: float = 1.0, settle_s: float = 0.1):
    """What the page shows of the workbench, as it changes: JSON frames for Handler._stream.

    The first frame is everything since ``after``; each later one carries the new
    events and the whole of the small state (status, the reply being written, budget,
    project, files). Nothing is sent while nothing changes. Files and the budget are
    looked at every ``idle_s`` even when the conversation is quiet; ``settle_s`` lets a
    burst of changes (a reply being written) go out together.
    """
    shown, version = None, -1
    while True:
        version = ws.session.wait_change(version, idle_s)
        snap = ws.session.snapshot(generation, after)
        state = {key: snap.get(key) for key in ("generation", "running", "started", "busy", "live", "meter")}
        state.update(budget=ws.budget(), project=ws.info(), files=ws.files(), desks=ws.desk_states())
        events = snap["events"]
        if events or state != shown:
            if snap["generation"] != generation:
                after = 0
            generation, shown = snap["generation"], state
            after = events[-1]["n"] + 1 if events else after
            yield json.dumps({**state, "events": events}).encode()
        else:
            yield None
        time.sleep(settle_s)


WORKSPACES: dict[str, Workspace] = {}
_workspaces_lock = threading.Lock()


def workspace(user: str) -> Workspace:
    with _workspaces_lock:
        if user not in WORKSPACES:
            BACKUP.restore(user)            # a rebuilt instance: their ledger back before their wallet opens
            WORKSPACES[user] = Workspace(user)
        return WORKSPACES[user]


USAGE = DATA / "usage.json"            # minutes counted each day: the service up, emulators, agents, desks, pages


def count_minute(now: float) -> None:
    """Add this minute to the day's counts (the admin dashboard's uptime and emulator time)."""
    day = time.strftime("%Y-%m-%d", time.gmtime(now))
    try:
        usage = json.loads(USAGE.read_text())
    except (OSError, ValueError):
        usage = {}
    counts = usage.setdefault(day, {})
    desks = [(ws, desk) for ws in list(WORKSPACES.values()) for desk in list(ws.desks.values())]
    fuse = [ws.home.name for ws, desk in desks if desk.bench.running]
    for key, minutes in (("service", 1), ("fuse", len(fuse)), ("agent", running_requests()), ("desks", len(desks)),
                         ("pages", sum(1 for ws in list(WORKSPACES.values()) if ws.watching))):
        counts[key] = counts.get(key, 0) + minutes
    people = counts.setdefault("fuse_by_person", {})
    for person in fuse:
        people[person] = people.get(person, 0) + 1
    try:
        USAGE.parent.mkdir(parents=True, exist_ok=True)
        USAGE.write_text(json.dumps(usage))
    except OSError:
        pass


def _janitor() -> None:
    """Close idle desks and put workbenches no page is watching to sleep (see Workspace.tidy); count the minute."""
    while True:
        time.sleep(60)
        count_minute(time.time())
        if running_requests() or any(ws.watching for ws in list(WORKSPACES.values())):
            in_use()                        # agents at work, or a page open: the service stays up
        for ws in list(WORKSPACES.values()):
            ws.tidy(time.time())
        BACKUP.sync()


# -- sign-in ------------------------------------------------------------------

_jwks = None
_verified: dict[str, tuple[str, float, str]] = {}  # token -> (user, expiry, address): the signature is checked once


def user_of(token: str) -> tuple[str, str] | None:
    """The signed-in person a Cognito ID token belongs to, and their address; None if it is not a good one."""
    global _jwks
    known = _verified.get(token)
    if known:
        return (known[0], known[2]) if known[1] > time.time() else None
    import jwt

    if _jwks is None:
        region = POOL.split("_")[0]
        _jwks = jwt.PyJWKClient(f"https://cognito-idp.{region}.amazonaws.com/{POOL}/.well-known/jwks.json")
    try:
        claims = jwt.decode(token, _jwks.get_signing_key_from_jwt(token).key, algorithms=["RS256"], audience=CLIENT,
                            issuer=f"https://cognito-idp.{POOL.split('_')[0]}.amazonaws.com/{POOL}")
    except Exception:
        return None
    user = str(claims.get("sub", ""))
    if claims.get("token_use") != "id" or not re.fullmatch(r"[0-9a-f-]{36}", user):
        return None
    if len(_verified) > 1000:
        _verified.clear()
    _verified[token] = (user, float(claims["exp"]), str(claims.get("email", "")))
    return user, _verified[token][2]


class Handler(BaseHTTPRequestHandler):
    server_version = "specdev"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # keep the console quiet
        pass

    def end_headers(self) -> None:
        if self.path.startswith("/mcp/"):   # read by the assistants' UI, which lives on another origin
            self.send_header("Access-Control-Allow-Origin", "*")
        super().end_headers()

    def do_OPTIONS(self) -> None:
        self.send_response(204)
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Accept, Mcp-Session-Id, Mcp-Protocol-Version")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _send(self, code: int, body: bytes, content_type: str, download: str | None = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if download:
            self.send_header("Content-Disposition", f'attachment; filename="{download}"')
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code: int, data) -> None:
        self._send(code, json.dumps(data).encode(), "application/json")

    def _workspace(self) -> Workspace | None:
        """The caller's workbench; None (after answering 401) if they are not signed in."""
        if not POOL:
            return workspace("local")
        morsel = SimpleCookie(self.headers.get("Cookie", "")).get(COOKIE)
        signed_in = user_of(morsel.value) if morsel else None
        if signed_in is None:
            self._json(401, {"error": "sign in"})
            return None
        user, email = signed_in
        home = DATA / user
        if admin.suspended(home):
            self._json(403, {"error": "Your access to the workbench has been suspended."})
            return None
        ws = workspace(user)
        ws.email = email
        admin.seen(ws.home, email)
        return ws

    def _assistant(self, path: str) -> tuple[Workspace, list[str]] | None:
        """For /mcp/<key>/...: the workbench assistants use and the rest of the path; None after answering 404."""
        parts = path.split("/")
        if not MCP_KEY or len(parts) < 3 or not hmac.compare_digest(parts[2].encode(), MCP_KEY.encode()):
            self._json(404, {"error": "not found"})
            return None
        ws = workspace(MCP_USER)
        ws.active, ws.asleep = time.time(), False
        in_use()
        return ws, parts[3:]

    def _stream(self, frames) -> None:
        """A response that lasts as long as the page listens: each item is a 4-byte length, then its bytes.

        ``frames`` yields bytes to send, or None when there is nothing new; an empty item
        is sent every couple of seconds so that the connection is not taken for dead.
        """
        self.close_connection = True
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        sent = time.monotonic()
        try:
            for frame in frames:
                if frame:
                    self.wfile.write(len(frame).to_bytes(4, "big") + frame)
                    sent = time.monotonic()
                elif time.monotonic() - sent > 2:
                    self.wfile.write(bytes(4))
                    sent = time.monotonic()
                self.wfile.flush()
        except OSError:
            pass                                        # the page went away
        finally:
            frames.close()

    @staticmethod
    def _screen(ws: Workspace):
        last = None
        while True:
            png = ws.bench.view()
            yield png if png and png != last else None
            last = png or last
            time.sleep(FRAME_S)

    @staticmethod
    def _sound(ws: Workspace):
        """The emulator's sound: first a line describing the samples, then the samples, silence left out.

        To keep it light it is sent as one channel at half the rate: every other sample of the left channel.
        """
        step = workbench.SOUND_FROM["channels"] * 2
        yield json.dumps({"rate": workbench.SOUND_FROM["rate"] // 2, "channels": 1}).encode()
        tap = listener = None
        try:
            while True:
                if ws.bench.audio is not tap:           # the emulator was started or replaced
                    if tap:
                        tap.leave(listener)
                    tap = ws.bench.audio
                    listener = tap.listen() if tap else None
                try:
                    chunk = listener.get(timeout=0.25) if listener else time.sleep(0.25)
                except queue.Empty:
                    chunk = None
                chunk = array.array("h", chunk)[0::step].tobytes() if chunk else b""
                yield chunk if chunk.count(chunk[:2]) * 2 < len(chunk) else None
        finally:
            if tap:
                tap.leave(listener)

    def do_GET(self) -> None:
        url = urllib.parse.urlsplit(self.path)
        query = {k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()}
        if url.path in ("/", "/index.html"):
            return self._send(200, (STATIC / "index.html").read_bytes(), "text/html; charset=utf-8")
        if url.path in ("/admin", "/admin.html"):
            return self._send(200, (STATIC / "admin.html").read_bytes(), "text/html; charset=utf-8")
        if url.path.startswith("/mcp/"):
            found = self._assistant(url.path)
            if found is None:
                return
            ws, rest = found
            base = f"{PUBLIC_URL}/mcp/{MCP_KEY}"
            if rest == ["screen.stream"]:
                return self._stream(self._screen(ws))
            if rest == ["sound.stream"]:
                return self._stream(self._sound(ws))
            if rest == ["state"]:
                return self._json(200, mcp.state(ws, base))
            wanted = mcp.download(ws, rest[1], urllib.parse.unquote(rest[2])) if len(rest) == 3 and rest[0] == "file" else None
            if wanted is None:
                return self._json(405 if not rest else 404, {"error": "post JSON-RPC messages here"})
            return self._send(200, wanted[0], "application/octet-stream", download=wanted[1])
        # Share links and the emulator they play in. Hosted these come from the bucket, not from here.
        if url.path.startswith("/play/") and SHARED_NAME.fullmatch(url.path[6:]):
            path = SHARES.folder / url.path[6:]
            if path.is_file():
                return self._send(200, path.read_bytes(), CONTENT_TYPES.get(path.suffix, "application/octet-stream"))
            return self._json(404, {"error": "not shared"})
        if url.path.startswith("/player/") and PLAYER_NAME.fullmatch(url.path[8:]):
            try:
                path = ensure_player(DATA / "player") / url.path[8:]
            except Exception:
                return self._json(502, {"error": "the emulator for share links could not be fetched"})
            if path.is_file():
                return self._send(200, path.read_bytes(), CONTENT_TYPES.get(path.suffix, "application/octet-stream"))
            return self._json(404, {"error": "not found"})
        if url.path == "/api/config":
            return self._json(200, {"auth": {"domain": AUTH_DOMAIN, "client": CLIENT, "cookie": COOKIE} if POOL else None})
        ws = self._workspace()
        if ws is None:
            return
        try:
            if url.path == "/api/events.stream":
                ws.watching += 1            # a page is open: the project it shows stays at work
                try:
                    return self._stream(event_frames(ws, int(query.get("generation", 0)), int(query.get("after", 0))))
                finally:
                    ws.watching -= 1
            if url.path.startswith("/api/admin/"):
                if not ws.is_admin:
                    return self._json(403, {"error": "This is for the workbench's administrators."})
                if url.path == "/api/admin/people":
                    return self._json(200, {"people": admin.people(DATA, POOL_ADMIN, wallet_of if POOL else lambda h: None),
                                            "you": ws.home.name, "hosted": bool(POOL), "grants": [100, 500, 1000, 5000]})
                if url.path == "/api/admin/stats":
                    live = {"running": running_requests(), "people_online": sum(1 for w in list(WORKSPACES.values()) if w.watching),
                            "desks": sum(len(w.desks) for w in list(WORKSPACES.values())), "machine": ws.stats()}
                    return self._json(200, {**admin.stats(DATA), "pricing": admin.pricing(DATA), "live": live})
                if url.path == "/api/admin/log":
                    home = DATA / query.get("id", "")
                    if admin.PERSON_ID.fullmatch(home.name) and home.is_dir():
                        return self._json(200, {"log": admin.log_tail(home)})
            if url.path == "/api/history":
                return self._json(200, {"versions": ws.library.current.versions()[::-1]})
            if url.path == "/api/history/file":
                data = ws.library.current.version_file(int(query.get("n", 0)), query.get("name", ""))
                if data is not None:
                    return self._send(200, data, "text/plain; charset=utf-8")
            if url.path == "/api/wallet":
                return self._json(200, {"wallet": ws.budget(), "history": ws.wallet.history() if ws.wallet else [],
                                        "bands": credits.BANDS})
            if url.path == "/api/memory":
                return self._json(200, {"notes": ws.memory.notes()})
            if url.path == "/api/events":
                snapshot = ws.session.snapshot(int(query.get("generation", 0)), int(query.get("after", 0)))
                return self._json(200, {**snapshot, "budget": ws.budget(), "project": ws.info()})
            if url.path == "/api/screen.stream":
                return self._stream(self._screen(ws))
            if url.path == "/api/sound.stream":
                return self._stream(self._sound(ws))
            if url.path == "/api/screen.png":
                png = ws.bench.view()
                return self._send(200, png, "image/png") if png else self._send(204, b"", "image/png")
            if url.path == "/api/stats":
                return self._json(200, ws.stats())
            if url.path == "/api/files":
                return self._json(200, ws.files())
            if url.path == "/api/projects":
                return self._json(200, {"current": ws.library.current.id, "projects": ws.library.summaries(),
                                        "folders": ws.library.folders, "desks": ws.desk_states()})
            if url.path == "/api/run-frame":
                project = ws.library.projects.get(query.get("project", ""))
                ident = query.get("id", "")
                if project and RUN_ID.fullmatch(ident) and (project.folder / "runs" / f"{ident}.png").is_file():
                    return self._send(200, (project.folder / "runs" / f"{ident}.png").read_bytes(), "image/png")
            if url.path == "/api/thumb":
                project = ws.library.projects.get(query.get("id", ""))
                if project and (project.folder / "thumb.png").is_file():
                    return self._send(200, (project.folder / "thumb.png").read_bytes(), "image/png")
            if url.path == "/api/file":
                path = ws.bench.path(query.get("name", ""))
                suffix = path.suffix.lower()
                if path.is_file() and suffix in SOURCE_TYPES:
                    return self._send(200, path.read_bytes(), "text/plain; charset=utf-8")
                if path.is_file() and suffix in IMAGES:
                    return self._send(200, path.read_bytes(), IMAGES[suffix])
                if path.is_file() and suffix in DOWNLOADS:
                    return self._send(200, path.read_bytes(), "application/octet-stream", download=path.name)
        except (ValueError, workbench.BenchError):
            return self._json(400, {"error": "bad request"})
        self._json(404, {"error": "not found"})

    @staticmethod
    def _admin(ws: Workspace, path: str, body: dict) -> dict:
        """The admin page's changes: invite someone, grant credit, suspend or restore someone."""
        if not ws.is_admin:
            raise Refused("This is for the workbench's administrators.")
        if path == "/api/admin/invite":
            email = str(body.get("email", "")).strip()
            if not admin.EMAIL.fullmatch(email):
                raise Refused("That does not look like an email address.")
            if POOL_ADMIN is None:
                raise Refused("Inviting people needs the hosted workbench.")
            try:
                POOL_ADMIN.invite(email)
            except Exception as exc:
                raise Refused(f"Cognito did not accept that: {getattr(exc, 'response', {}).get('Error', {}).get('Message') or exc}") from None
            return {"invited": email}
        user = str(body.get("id", ""))
        home = DATA / user
        if not admin.PERSON_ID.fullmatch(user):
            raise Refused("Who?")
        if path == "/api/admin/grant":
            amount = body.get("amount")
            if not isinstance(amount, int) or isinstance(amount, bool) or not 0 < amount <= admin.MAX_GRANT:
                raise Refused(f"Grant between 1 and {admin.MAX_GRANT:,} cycles.")
            if not POOL:
                raise Refused("There are no cycles to grant on your own machine.")
            home.mkdir(parents=True, exist_ok=True)
            BACKUP.restore(user)            # never open a fresh wallet over one that is only in S3
            wallet(home).grant(amount, "admin", note=str(body.get("note") or "From the workbench"), by=ws.email)
            log_entry(home, {"at": credits.stamp(), "grant": amount, "by": ws.email})
            return {"account": wallet_of(home)}
        if path == "/api/admin/suspend":
            on = bool(body.get("suspended"))
            if user == ws.home.name and on:
                raise Refused("You cannot suspend yourself.")
            if POOL_ADMIN is not None:
                POOL_ADMIN.enable(user, not on)
            home.mkdir(parents=True, exist_ok=True)
            admin.update_person(home, suspended=on)
            if on and user in WORKSPACES:
                WORKSPACES[user].stop_all()
            return {"suspended": on}
        raise Refused("Unknown request.")

    def do_POST(self) -> None:
        path = urllib.parse.urlsplit(self.path).path
        length = int(self.headers.get("Content-Length") or 0)
        # Only this page may post: a form on another site cannot send JSON without a preflight.
        if self.headers.get("Content-Type", "").split(";")[0].strip() != "application/json":
            self.close_connection = True
            return self._json(415, {"error": "send JSON"})
        if length > MAX_BODY:
            self.close_connection = True
            return self._json(400, {"error": "too much to send at once"})
        raw = self.rfile.read(length)
        if path.startswith("/mcp/"):
            found = self._assistant(path)
            if found is None:
                return
            try:
                message = json.loads(raw)
            except ValueError:
                return self._json(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "bad JSON"}})
            base = f"{PUBLIC_URL}/mcp/{MCP_KEY}"
            answers = [a for a in (mcp.handle(found[0], m, base) for m in (message if isinstance(message, list) else [message])
                                   if isinstance(m, dict)) if a]
            if not answers:
                return self._send(202, b"", "application/json")
            return self._json(200, answers if isinstance(message, list) else answers[0])
        ws = self._workspace()
        if ws is None:
            return
        try:
            body = json.loads(raw or b"{}")
            if not isinstance(body, dict):
                raise ValueError
        except ValueError:
            return self._json(400, {"error": "bad JSON"})
        ws.active, ws.asleep = time.time(), False
        in_use()
        reply: dict = {"ok": True}
        try:
            if path == "/api/message":
                text, image = str(body.get("text", "")).strip(), body.get("image")
                if not text and not image:
                    raise Refused("Say what you want built.")
                ws.say(text, image if isinstance(image, dict) else None, str(body.get("kind", "")))
            elif path.startswith("/api/admin/"):
                reply.update(self._admin(ws, path, body))
            elif path == "/api/share":
                reply["link"] = ws.share()
            elif path == "/api/share/stop":
                ws.unshare()
            elif path == "/api/history/restore":
                if not isinstance(body.get("n"), int):
                    raise Refused("Which version?")
                reply["changed"] = ws.restore(body["n"])
            elif path == "/api/memory/forget":
                number = body.get("number")
                if not isinstance(number, int) or not 1 <= number <= len(ws.memory.notes()):
                    raise Refused("There is no such note.")
                ws.memory.forget(number)
                reply["notes"] = ws.memory.notes()
            elif path == "/api/stop":
                ws.session.stop()
            elif path == "/api/project/new":
                ws.switch(None)
            elif path == "/api/project/rename":
                ws.rename(str(body.get("name", "")), body.get("id"))
            elif path == "/api/project/favourite":
                ws.favourite(str(body.get("id", "")), bool(body.get("on")))
            elif path == "/api/project/move":
                ws.move(str(body.get("id", "")), str(body.get("folder", "")))
            elif path == "/api/project/delete":
                ws.delete_project(str(body.get("id", "")))
            elif path == "/api/project/stop":
                if str(body.get("id", "")) == ws.library.current.id:
                    raise Refused("The project you have open stays at work while the page is open.")
                ws.stop_desk(str(body.get("id", "")))
            elif path in ("/api/folder/new", "/api/folder/rename", "/api/folder/delete"):
                ws.folder(path.rsplit("/", 1)[1], str(body.get("name", "")), str(body.get("to", "")))
            elif path == "/api/project/open":
                ws.switch(str(body.get("id", "")))
            elif path == "/api/file":
                ws.save_file(str(body.get("name", "")), str(body.get("text", "")))
            elif path == "/api/run":
                reply["screen"] = ws.run_file(str(body.get("name", "")))
            elif path == "/api/reset":
                ws.bench.reset()
            elif path == "/api/keys":
                keys = body.get("keys")
                if not isinstance(keys, list) or not 1 <= len(keys) <= 4:
                    raise Refused("Which keys?")
                ws.bench.keys([str(key) for key in keys], bool(body.get("down")))
            elif path == "/api/topup":
                if not ws.hosted or body.get("pack") not in credits.PACKS:
                    raise Refused("There is no such pack.")
                ws.top_up(body["pack"])
                reply["budget"] = ws.budget()
            else:
                return self._json(404, {"error": "not found"})
        except (Refused, workbench.BenchError) as exc:
            return self._json(400, {"error": str(exc)})
        self._json(200, reply)


def serve(port: int = 8766, host: str = "127.0.0.1") -> None:
    if BACKUP.bucket:
        print(f"backup: {BACKUP.restore_all()} records brought back from S3", flush=True)
    server = ThreadingHTTPServer((host, port), Handler)
    server.daemon_threads = True
    in_use()
    threading.Thread(target=_janitor, daemon=True, name="specdev-janitor").start()
    print(f"specdev is running at http://{host}:{port}  (Ctrl+C to stop)", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("stopped")
    finally:
        for ws in list(WORKSPACES.values()):
            ws.bench.close()
