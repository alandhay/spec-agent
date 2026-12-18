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
import hmac
import json
import queue
import re
import threading
import time
import urllib.parse
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import admin, credits, mcp, payments, settings, subscriptions
from . import bench as workbench
from .backup import Backup
from .projects import SOURCE_TYPES
from .share import CONTENT_TYPES, ensure_player
from .workspaces import (
    DOWNLOADS,
    IMAGES,
    RUN_ID,
    SHARES,
    WORKSPACES,
    Refused,
    Workspace,
    apply_payment_event,
    buyer_of,
    log_entry,
    running_requests,
    wallet,
    wallet_of,
)

STATIC = Path(__file__).resolve().parent / "static"
PAGE_FILES = {"app.css": "text/css; charset=utf-8", "app.js": "text/javascript; charset=utf-8"}
MAX_BODY = 9 * 1024 * 1024              # a request with an uploaded picture in it
COOKIE = "specdev_token"
FRAME_S = 0.1 if workbench.WINDOWS else 0.04     # how often the screen stream looks for a new picture

POOL_ADMIN = admin.Pool(settings.POOL) if settings.POOL else None

BACKUP = Backup(settings.DATA, settings.BUCKET)                   # everyone's cycles, logs and memory; hosted, copied to the bucket
SHARED_NAME = re.compile(r"[A-Za-z0-9_-]{8,40}\.(html|tap|bas|asm|inc)")
PLAYER_NAME = re.compile(r"[A-Za-z0-9_-]+(/[A-Za-z0-9_-]+)*\.[a-z0-9.]+|COPYING")

def in_use() -> None:
    if settings.ACTIVITY:
        try:
            Path(settings.ACTIVITY).touch()
        except OSError:
            pass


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


_workspaces_lock = threading.Lock()


def workspace(user: str) -> Workspace:
    with _workspaces_lock:
        if user not in WORKSPACES:
            BACKUP.restore(user)            # a rebuilt instance: their ledger back before their wallet opens
            WORKSPACES[user] = Workspace(user)
        return WORKSPACES[user]


USAGE = settings.DATA / "usage.json"            # minutes counted each day: the service up, emulators, agents, desks, pages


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
        take_payments()
        BACKUP.sync()


INBOX = payments.Inbox(settings.BUCKET)


def _payment(event: dict) -> None:
    """Apply one event from Stripe, with its buyer's ledger brought back from S3 first if this machine lacks it."""
    person = buyer_of(event)
    if person:
        BACKUP.restore(person)
    apply_payment_event(event)


def take_payments() -> int:
    """Apply what the webhook Lambda left in the bucket (purchases, refunds, disputes) since last time."""
    if not settings.POOL or not settings.BUCKET:
        return 0
    INBOX.bucket = settings.BUCKET
    try:
        return INBOX.take(_payment)
    except Exception as exc:                # S3 unreachable: try again next minute
        print(f"payments: the inbox could not be read: {exc}", flush=True)
        return 0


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
        region = settings.POOL.split("_")[0]
        _jwks = jwt.PyJWKClient(f"https://cognito-idp.{region}.amazonaws.com/{settings.POOL}/.well-known/jwks.json")
    try:
        claims = jwt.decode(token, _jwks.get_signing_key_from_jwt(token).key, algorithms=["RS256"], audience=settings.CLIENT,
                            issuer=f"https://cognito-idp.{settings.POOL.split('_')[0]}.amazonaws.com/{settings.POOL}")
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

    def _back(self) -> str:
        return back_to(self.headers.get("Origin", ""))

    def _workspace(self) -> Workspace | None:
        """The caller's workbench; None (after answering 401) if they are not signed in."""
        if not settings.POOL:
            return workspace("local")
        morsel = SimpleCookie(self.headers.get("Cookie", "")).get(COOKIE)
        signed_in = user_of(morsel.value) if morsel else None
        if signed_in is None:
            self._json(401, {"error": "sign in"})
            return None
        user, email = signed_in
        home = settings.DATA / user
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
        if not settings.MCP_KEY or len(parts) < 3 or not hmac.compare_digest(parts[2].encode(), settings.MCP_KEY.encode()):
            self._json(404, {"error": "not found"})
            return None
        ws = workspace(settings.MCP_USER)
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
        if url.path[1:] in PAGE_FILES:                 # the page's style and script (deploy.py puts them in the bucket)
            return self._send(200, (STATIC / url.path[1:]).read_bytes(), PAGE_FILES[url.path[1:]])
        if url.path.startswith("/mcp/"):
            found = self._assistant(url.path)
            if found is None:
                return
            ws, rest = found
            base = f"{settings.PUBLIC_URL}/mcp/{settings.MCP_KEY}"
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
                path = ensure_player(settings.DATA / "player") / url.path[8:]
            except Exception:
                return self._json(502, {"error": "the emulator for share links could not be fetched"})
            if path.is_file():
                return self._send(200, path.read_bytes(), CONTENT_TYPES.get(path.suffix, "application/octet-stream"))
            return self._json(404, {"error": "not found"})
        if url.path == "/api/config":
            return self._json(200, {"auth": {"domain": settings.AUTH_DOMAIN, "client": settings.CLIENT, "cookie": COOKIE} if settings.POOL else None})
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
                    return self._json(200, {"people": admin.people(settings.DATA, POOL_ADMIN, wallet_of if settings.POOL else lambda h: None),
                                            "you": ws.home.name, "hosted": bool(settings.POOL), "grants": [100, 500, 1000, 5000],
                                            "plans": list(credits.PLANS)})
                if url.path == "/api/admin/stats":
                    live = {"running": running_requests(), "people_online": sum(1 for w in list(WORKSPACES.values()) if w.watching),
                            "desks": sum(len(w.desks) for w in list(WORKSPACES.values())), "machine": ws.stats()}
                    return self._json(200, {**admin.stats(settings.DATA), "pricing": admin.pricing(settings.DATA), "live": live})
                if url.path == "/api/admin/log":
                    home = settings.DATA / query.get("id", "")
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
                for kind in ("png", "gif"):           # a run's last frame, or a play-test's animation
                    path = project.folder / "runs" / f"{ident}.{kind}" if project and RUN_ID.fullmatch(ident) else None
                    if path and path.is_file():
                        return self._send(200, path.read_bytes(), f"image/{kind}")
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
        home = settings.DATA / user
        if not admin.PERSON_ID.fullmatch(user):
            raise Refused("Who?")
        if path == "/api/admin/grant":
            amount = body.get("amount")
            if not isinstance(amount, int) or isinstance(amount, bool) or not 0 < amount <= admin.MAX_GRANT:
                raise Refused(f"Grant between 1 and {admin.MAX_GRANT:,} cycles.")
            if not settings.POOL:
                raise Refused("There are no cycles to grant on your own machine.")
            home.mkdir(parents=True, exist_ok=True)
            BACKUP.restore(user)            # never open a fresh wallet over one that is only in S3
            wallet(home).grant(amount, "admin", note=str(body.get("note") or "From the workbench"), by=ws.email)
            log_entry(home, {"at": credits.stamp(), "grant": amount, "by": ws.email})
            return {"account": wallet_of(home)}
        if path == "/api/admin/plan":
            if not settings.POOL:
                raise Refused("There are no plans on your own machine.")
            plan, months = str(body.get("plan", "")), body.get("months", 1)
            home.mkdir(parents=True, exist_ok=True)
            BACKUP.restore(user)
            try:
                if plan == credits.FREE_PLAN:
                    subscriptions.end_gift(home)
                else:
                    if not isinstance(months, int) or isinstance(months, bool):
                        raise ValueError("Give a plan for 1 to 24 months.")
                    state = subscriptions.gift(home, plan, months)
                    wallet(home).allowance(state)
            except ValueError as exc:
                raise Refused(str(exc)) from None
            log_entry(home, {"at": credits.stamp(), "plan_given": plan, "months": months, "by": ws.email})
            return {"plan": subscriptions.view(subscriptions.read(home)), "account": wallet_of(home)}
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
            base = f"{settings.PUBLIC_URL}/mcp/{settings.MCP_KEY}"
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
                url = ws.top_up(body["pack"], self._back())
                if url:
                    reply["url"] = url
                reply["budget"] = ws.budget()
            elif path == "/api/topup/confirm":
                if not ws.hosted:
                    raise Refused("There is no such payment.")
                reply["added"] = ws.confirm_payment(str(body.get("session", "")))
                reply["budget"] = ws.budget()
            elif path == "/api/plan":
                if not ws.hosted:
                    raise Refused("There is no such plan.")
                url = ws.subscribe(str(body.get("plan", "")), str(body.get("billing", "monthly")), self._back())
                if url:
                    reply["url"] = url
                reply["budget"] = ws.budget()
            elif path == "/api/plan/manage":
                if not ws.hosted:
                    raise Refused("There is no subscription to manage.")
                reply["url"] = ws.manage(self._back())
            elif path == "/api/plan/confirm":
                if not ws.hosted:
                    raise Refused("There is no such subscription.")
                reply["plan"] = ws.confirm_subscription(str(body.get("session", "")))
                reply["budget"] = ws.budget()
            else:
                return self._json(404, {"error": "not found"})
        except (Refused, workbench.BenchError) as exc:
            return self._json(400, {"error": str(exc)})
        self._json(200, reply)


def back_to(origin: str) -> str:
    """Where Stripe sends a buyer back to: the site's address they came from (the Origin of their request),
    if it is one of the site's own names; else settings.PUBLIC_URL."""
    parts = urllib.parse.urlsplit(origin or "")
    public = urllib.parse.urlsplit(settings.PUBLIC_URL)
    if parts.scheme == "https" and parts.hostname and not parts.path.strip("/") and (
            parts.netloc.lower() == public.netloc.lower() or parts.hostname.lower() in settings.HOSTS):
        return f"https://{parts.netloc.lower()}"
    if parts.scheme == "http" and parts.hostname in ("127.0.0.1", "localhost") and not settings.POOL:
        return f"http://{parts.netloc}"
    return settings.PUBLIC_URL or f"http://127.0.0.1:{_port}"


_port = 8766


def serve(port: int = 8766, host: str = "127.0.0.1") -> None:
    global _port
    _port = port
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
