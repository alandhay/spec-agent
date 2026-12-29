"""One person's work: their workspace (projects, wallet, memory) and a desk for each project at work.

A Desk is one project at work, with its own emulator (Bench) and agent (Session); a Workspace
holds one person's desks, their library of projects, their memory and, hosted, their wallet of
cycles. The HTTP side (server.py) finds a person's Workspace in WORKSPACES and passes requests to it.
"""

from __future__ import annotations

import base64
import binascii
import json
import os
import re
import sys
import threading
import time
from pathlib import Path

from . import admin, credits, payments, settings, subscriptions
from . import bench as workbench
from .agent import Session, second_program
from .memory import Memory
from .projects import SOURCE_TYPES, UNNAMED, Library
from .share import Shares

DOWNLOADS = (".tap", ".sna", ".z80", ".bin")
IMAGES = {".png": "image/png", ".jpg": "image/jpeg", ".gif": "image/gif", ".webp": "image/webp"}
MAX_IMAGE = 6 * 1024 * 1024
RUN_ID = re.compile(r"[A-Za-z0-9_-]{6,80}")       # a tool use id, which names a run's saved frame
SHARES = Shares(settings.DATA / "shared", settings.BUCKET)   # everyone's share links; hosted, served from the bucket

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
    return {"granted": settings.STARTING_BUDGET, "spent": round(sum(v for v in earlier if isinstance(v, (int, float))), 4)}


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


# -- buying cycles (payments.py) ----------------------------------------------------------------

PERSON = re.compile(r"[0-9a-f-]{36}|local")


def _buyer_home(person: str) -> Path:
    if not PERSON.fullmatch(person or ""):
        raise payments.PaymentError(f"A payment for someone who cannot be: {person!r}.")
    return settings.DATA / person


def credit_session(session: dict) -> dict | None:
    """Add the cycles of a paid Checkout Session to its buyer's wallet, once.

    The grant; None when the session is not a paid purchase of a pack, or its cycles were added already.
    (The buyer's ledger must be on this machine: the server restores it from S3 first, see server._payment.)
    """
    found = payments.paid_pack(session)
    if found is None:
        return None
    person, pack = found
    home = _buyer_home(person)
    grant = wallet(home).buy(pack, payment=session["id"], payment_intent=session.get("payment_intent") or "",
                             amount=session.get("amount_total"), test=not session.get("livemode"))
    if grant:
        log_entry(home, {"at": credits.stamp(), "top_up": credits.PACKS[pack]["price"], "currency": credits.CURRENCY,
                         "pack": pack, "cycles": grant["cycles"], "payment": session["id"]})
    return grant


def take_back(event: dict) -> dict | None:
    """A refund or dispute of a pack's payment: take back its cycles that are not spent yet (Wallet.revoke)."""
    thing = (event.get("data") or {}).get("object") or {}
    intent = thing.get("payment_intent")
    if not intent:
        return None
    if event.get("type") == "charge.refunded":
        amount = int(thing.get("amount") or 0)
        share, why = (int(thing.get("amount_refunded") or 0) / amount if amount else 1.0), "refunded"
    else:
        share, why = 1.0, "disputed"
    person = (thing.get("metadata") or {}).get("person")
    if not person:                       # a dispute carries no metadata: ask Stripe whose payment it was
        client = payments.stripe()
        if client is None:
            raise payments.PaymentError("Stripe is not set up, so whose payment this was cannot be found.")
        person = (client.payment(intent).get("metadata") or {}).get("person")
    if not person:
        return None                      # not one of ours
    home = _buyer_home(person)
    if not (home / "ledger.jsonl").exists():
        return None
    w = wallet(home)
    grant = w.bought_with(intent)
    if grant is None:
        return None
    taken = w.revoke(grant["id"], share, why, payment_intent=intent, event=event.get("id"))
    if taken:
        log_entry(home, {"at": credits.stamp(), "taken_back": taken["cycles"], "why": why, "pack": grant.get("pack"),
                         "payment": grant.get("payment")})
    return taken


def subscribed(session: dict) -> dict | None:
    """A Checkout Session for a subscription completed: note the person's Stripe customer and subscription
    (the plan and its paid period come with the subscription's and the invoice's own events). With the
    subscription expanded (the page's return, Workspace.confirm_subscription) and paid, the plan starts now."""
    if session.get("mode") != "subscription" or not session.get("subscription"):
        return None
    person = subscriptions.person_of(session)
    if not person:
        return None
    home = _buyer_home(person)
    sub = session["subscription"]
    if isinstance(sub, dict):
        state = subscriptions.apply_subscription(home, sub, float(session.get("created") or time.time()),
                                                 paid=session.get("payment_status") == "paid")
    else:
        def note(state: dict) -> dict:
            if state.get("id") == sub:
                return state
            if state.get("source") == "stripe" and state.get("status") in credits.PAYING:
                return {**state, "customer": state.get("customer") or subscriptions._id(session.get("customer"))}
            return {"id": sub, "customer": subscriptions._id(session.get("customer")), "source": "stripe",
                    "status": "incomplete", "updated": 0, "paid_until": 0}
        state = subscriptions.change(home, note)
    log_entry(home, {"at": credits.stamp(), "subscribed": (session.get("metadata") or {}).get("plan"),
                     "billing": (session.get("metadata") or {}).get("billing"), "payment": session.get("id")})
    return state


def apply_payment_event(event: dict) -> dict | None:
    """One event from Stripe (through the webhook's inbox): a purchase completed, refunded or disputed; a
    subscription made, changed or ended; a subscription's invoice paid."""
    kind = event.get("type")
    thing = (event.get("data") or {}).get("object") or {}
    if kind in ("checkout.session.completed", "checkout.session.async_payment_succeeded"):
        if thing.get("mode") == "subscription":
            return subscribed(thing)
        return credit_session(thing)
    if kind in ("charge.refunded", "charge.dispute.created"):
        return take_back(event)
    if kind in subscriptions.SUBSCRIPTION_EVENTS + subscriptions.INVOICE_EVENTS:
        person = subscriptions.person_of(thing)
        if not person:
            return None                     # not one of ours
        home = _buyer_home(person)
        if kind in subscriptions.INVOICE_EVENTS:
            state = subscriptions.apply_invoice(home, thing)
        else:
            state = subscriptions.apply_subscription(home, thing, float(event.get("created") or time.time()))
        if state and (home / "ledger.jsonl").exists():
            wallet(home).allowance(state)   # this month's cycles now, rather than when they next look
        return state
    return None


def buyer_of(event: dict) -> str | None:
    """The person an event is about, when it says (so their ledger can be restored before it is applied)."""
    thing = (event.get("data") or {}).get("object") or {}
    return subscriptions.person_of(thing)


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
                               limit=(lambda: ws.hold(project.id)) if ws.hosted else None)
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
        if tool == "play_test":                     # the whole play-test, animated
            picture, kind = self.bench.last_gif, "gif"
        else:
            picture, kind = (self.bench.last_png if tool in ("run_program", "debug_program") else None), "png"
        if not picture or not RUN_ID.fullmatch(tool_id):
            return None
        (self.project.folder / "runs").mkdir(exist_ok=True)
        (self.project.folder / "runs" / f"{tool_id}.{kind}").write_bytes(picture)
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
    open. Every other desk carries on with its request and is closed after settings.IDLE_DESK_S without
    anything to do, or when the person stops it. At most settings.MAX_DESKS are open at once.
    """

    def __init__(self, user: str) -> None:
        self.hosted = bool(settings.POOL)
        self.home = settings.DATA / (user if settings.POOL else "local")
        self.home.mkdir(parents=True, exist_ok=True)
        self.library = Library(self.home, settings.BUCKET, f"library/{user}")
        self.memory = Memory(self.home / "memory.json")
        self.desks: dict[str, Desk] = {}
        self._desks_lock = threading.RLock()
        self.watching = 0                   # pages following this workbench (open event streams)
        self.active = time.time()
        self.asleep = False
        self.email = ""                     # hosted: the sign-in address, from the token
        self._cpu: tuple[float, float] | None = None
        self.wallet = wallet(self.home) if self.hosted else None
        self._free_day = ""                 # the day the free cycles were last looked at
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
            most = self.max_desks
            while len(self.desks) >= most and idle:
                self.stop_desk(idle.pop(0).project.id)
            if len(self.desks) >= most:
                more = "" if not self.hosted or most >= settings.MAX_DESKS else " A bigger plan lets more work at once."
                raise Refused((f"{most} projects are working at once already." if most > 1 else
                               "Another project is working already.") + " Stop one, or wait for it to finish." + more)
            desk = self.desks[project.id] = Desk(self, project)
            return desk

    @property
    def max_desks(self) -> int:
        """How many projects may work at once: hosted, as many as the person's plan allows."""
        return min(settings.MAX_DESKS, self.plan["desks"]) if self.hosted else settings.MAX_DESKS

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
            if desk.session.running or now - desk.active < settings.IDLE_DESK_S:
                continue
            if not focused:
                self.stop_desk(desk.project.id)
            elif not self.watching and not self.asleep and now - self.active > settings.IDLE_S:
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
        state = subscriptions.read(self.home)
        if self._free_day != today:
            self._free_day = today
            self.wallet.comeback(state)     # back after a long while: free cycles again
            self.wallet.weekly()          # once a week; asked every day, as the welcome back is
        if state:
            self.wallet.allowance(state)
        plan = credits.plan_of(state)
        return {**self.wallet.summary(plan["limit"]), "buy": self.can_buy, "plan": subscriptions.view(state)}

    @property
    def plan(self) -> dict:
        """The plan this person has now (credits.PLANS, with its ``id``); the free one on your own machine."""
        return credits.plan_of(subscriptions.read(self.home) if self.hosted else None)

    def hold(self, key: str) -> int:
        """Set cycles aside for a request: up to what one request may use on the person's plan."""
        return self.wallet.hold(key, self.plan["limit"])

    @property
    def is_admin(self) -> bool:
        return not self.hosted or self.email.lower() in settings.ADMINS

    @property
    def can_buy(self) -> bool:
        """May this person add a pack from the page? With Stripe set up, everyone (they pay); without it,
        admins and everyone when settings.FREE_PACKS, free."""
        return payments.enabled() or settings.FREE_PACKS or self.is_admin

    def top_up(self, pack: str, back: str = "") -> str | None:
        """Buy a pack. With Stripe: the address of Stripe's payment page, which sends the person back to
        ``back`` (the cycles are added when it confirms the payment). Without: the pack, free, now; None."""
        client = payments.stripe()
        if client is not None:
            try:
                return client.checkout(self.home.name, self.email, pack, back)["url"]
            except payments.PaymentError as exc:
                print(f"payments: checkout for {self.home.name}: {exc}", flush=True)
                raise Refused("The payment page could not be opened. Try again in a minute.") from None
        if not self.can_buy:
            raise Refused("Cycles are not on sale yet. Ask the workbench's admin for more.")
        grant = self.wallet.buy(pack)
        log_entry(self.home, {"at": credits.stamp(), "top_up": credits.PACKS[pack]["price"], "currency": credits.CURRENCY,
                              "pack": pack, "cycles": grant["cycles"], "free": True})
        return None

    def confirm_payment(self, session_id: str) -> int:
        """Back from Stripe's page: add the pack's cycles if Stripe says the session is paid and is this
        person's. The cycles added (0 if the webhook got there first)."""
        client = payments.stripe()
        if client is None or not re.fullmatch(r"cs_(test|live)_[A-Za-z0-9]{8,200}", session_id or ""):
            raise Refused("There is no such payment.")
        try:
            session = client.session(session_id)
        except payments.PaymentError as exc:
            print(f"payments: confirming {session_id}: {exc}", flush=True)
            raise Refused("Stripe could not be asked about the payment. Your cycles will arrive in a few minutes.") from None
        if session.get("client_reference_id") != self.home.name:
            raise Refused("That payment is not yours.")
        if session.get("payment_status") != "paid":
            raise Refused("Stripe has not had the payment yet. Your cycles are added as soon as it arrives.")
        grant = credit_session(session)
        return grant["cycles"] if grant else 0

    def subscribe(self, plan: str, billing: str, back: str = "") -> str | None:
        """Take a plan. With Stripe: the address of its payment page (or, for someone who pays for a plan
        already, of its billing portal, where plans are changed). Without: the plan, free for a month,
        for those who may add packs free; None."""
        if plan not in credits.PLANS or plan == credits.FREE_PLAN or billing not in credits.BILLING:
            raise Refused("There is no such plan.")
        state = subscriptions.read(self.home)
        client = payments.stripe()
        if client is not None:
            paying = state.get("source") == "stripe" and state.get("status") in credits.PAYING + ("past_due",)
            try:
                if paying and state.get("customer"):
                    return client.portal(state["customer"], back)
                customer = state.get("customer", "") if state.get("source") == "stripe" else ""
                return client.subscribe(self.home.name, self.email, customer, plan, billing, back)["url"]
            except payments.PaymentError as exc:
                print(f"payments: subscribing {self.home.name} to {plan}: {exc}", flush=True)
                raise Refused("The payment page could not be opened. Try again in a minute.") from None
        if not self.can_buy:
            raise Refused("Plans are not on sale yet. Ask the workbench's admin.")
        try:
            subscriptions.gift(self.home, plan, 1, why="free")
        except ValueError as exc:
            raise Refused(str(exc)) from None
        log_entry(self.home, {"at": credits.stamp(), "subscribed": plan, "billing": billing, "free": True})
        return None

    def manage(self, back: str = "") -> str:
        """The address of Stripe's billing portal, where the person changes or cancels their plan."""
        state, client = subscriptions.read(self.home), payments.stripe()
        if client is None or state.get("source") != "stripe" or not state.get("customer"):
            raise Refused("There is no subscription to manage.")
        try:
            return client.portal(state["customer"], back)
        except payments.PaymentError as exc:
            print(f"payments: billing portal for {self.home.name}: {exc}", flush=True)
            raise Refused("The billing page could not be opened. Try again in a minute.") from None

    def confirm_subscription(self, session_id: str) -> str:
        """Back from Stripe's page after subscribing: start the plan if Stripe says it is paid and is this
        person's (the webhook does the same if this never happens). The plan they have now."""
        client = payments.stripe()
        if client is None or not re.fullmatch(r"cs_(test|live)_[A-Za-z0-9]{8,200}", session_id or ""):
            raise Refused("There is no such subscription.")
        try:
            session = client.session(session_id, "subscription")
        except payments.PaymentError as exc:
            print(f"payments: confirming {session_id}: {exc}", flush=True)
            raise Refused("Stripe could not be asked about the subscription. Your plan will start in a few minutes.") from None
        if session.get("client_reference_id") != self.home.name:
            raise Refused("That subscription is not yours.")
        if session.get("payment_status") != "paid":
            raise Refused("Stripe has not had the payment yet. Your plan starts as soon as it arrives.")
        state = subscribed(session) or {}
        self.wallet.allowance(state)
        return credits.plan_of(state)["id"]

    def _gate(self) -> str | None:
        budget = self.budget()
        if budget and budget["available"] < 1:
            return ("You have no cycles left." if not budget["held"] else
                    "Your other projects at work are holding the rest of your cycles.") + (
                       " Add a cassette of cycles, or take a plan, to carry on." if self.can_buy
                       else " Ask the workbench's admin for more.")
        if running_requests() >= settings.MAX_RUNNING:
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


WORKSPACES: dict[str, Workspace] = {}     # everyone's, by person (see server.workspace)


def running_requests() -> int:
    """Requests being worked on now, by everyone's desks."""
    return sum(desk.session.running for ws in list(WORKSPACES.values()) for desk in list(ws.desks.values()))
