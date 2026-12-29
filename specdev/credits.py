"""Cycles: what people spend on the workbench, priced from the tokens the models use.

Three layers (CREDITS.md has the reasoning):

* the cost: tokens by model and kind, as each request reports them (agent._usage). Kept in log.jsonl;
  never shown to the people using the workbench.
* the price: a rate card (rates.json) that says how many cycles a million tokens of each kind cost,
  for each class of model (quick, standard, deep, frontier: matched from the model id). Cards are
  versioned and every charge records the version it was priced with. A card is worked out from the
  vendor's prices x the markup / what a cycle is worth (a cent), so changing models or prices is
  a new card, not a change in what a cycle is.
* the wallet: each person's ledger.jsonl of grants (welcome, weekly, bought packs, rewards, carried
  over from the old dollar budgets, admin grants), charges and refunds. A grant may expire; spending
  takes from the grant that expires soonest first, so bought cycles (which never do) go last.
  Requests hold cycles while they run (at most the per-request limit) and are charged when they
  finish: never more than was held, so there is no overdraft.

Standard library only.
"""

from __future__ import annotations

import calendar
import fnmatch
import json
import math
import os
import threading
import time
import uuid
from pathlib import Path

RATES = Path(__file__).resolve().parent / "rates.json"


def week_of(t: float) -> str:
    """The ISO week a moment falls in, UTC: "2026-W51"."""
    return time.strftime("%G-W%V", time.gmtime(t))
TOKEN_KINDS = ("input", "output", "cache_read", "cache_write")
DAY = 86400

WELCOME = int(os.environ.get("SPECDEV_WELCOME_CYCLES", "300"))       # a new person's first grant (30 days)
WEEKLY = int(os.environ.get("SPECDEV_WEEKLY_CYCLES", "50"))          # free each week (Monday, UTC), gone at the end of it
REQUEST_LIMIT = int(os.environ.get("SPECDEV_REQUEST_LIMIT", "500"))  # a request pauses when it has used this many
FREE_DAYS = 30                                                       # how long welcome and reward grants last
# Free cycles (the welcome and the weekly ones) are for a person's first FREE_MONTHS. After that they stop, until
# the person has been away (no requests) for COMEBACK_MONTHS, or their plan ended that long ago: then a welcome
# back (WELCOME cycles, FREE_DAYS) opens another FREE_MONTHS of weekly cycles, to bring them back.
FREE_MONTHS = int(os.environ.get("SPECDEV_FREE_MONTHS", "3"))
COMEBACK_MONTHS = int(os.environ.get("SPECDEV_COMEBACK_MONTHS", "3"))
OPENS_FREE = ("welcome", "comeback", "carried")                     # grants that start a free period

# Cassette lengths: what a person can buy. The price is in pounds (CURRENCY); the bigger packs carry a bonus.
CURRENCY, SYMBOL = "gbp", "\u00a3"
PACKS = {
    "C15": {"cycles": 500, "price": 5, "label": "C15", "note": "a few small programs"},
    "C30": {"cycles": 1000, "price": 10, "label": "C30", "note": "a game, with room to polish it"},
    "C60": {"cycles": 2100, "price": 20, "label": "C60", "note": "two games (+5%)"},
    "C90": {"cycles": 4400, "price": 40, "label": "C90", "note": "four or five games (+10%)"},
}
# Plans: a monthly allowance of cycles for a monthly or annual fee (prices in pounds; annual = ten months).
# Each month's allowance lasts that month and ROLLOVER_MONTHS more, then expires; spending takes the soonest
# to expire first, so weekly cycles go before the allowance and bought packs (which never expire) last.
# A plan also sets how much one request may hold (``limit``) and how many projects work at once (``desks``).
# The cycles are about 20-40% more than the same money buys in packs, more on the bigger plans; see CREDITS.md.
FREE_PLAN = "ZX81"
PLANS = {
    "ZX81": {"label": "ZX81", "monthly": 0, "annual": 0, "cycles": 0, "limit": REQUEST_LIMIT, "desks": 1,
             "note": f"free: {WELCOME} cycles to start and {WEEKLY} a week for your first {FREE_MONTHS} months"},
    "16K": {"label": "16K", "monthly": 5, "annual": 50, "cycles": 600, "limit": REQUEST_LIMIT, "desks": 1,
            "note": "a couple of programs a month"},
    "48K": {"label": "48K", "monthly": 12, "annual": 120, "cycles": 1500, "limit": 1000, "desks": 2,
            "note": "a game a month, with polish", "popular": True},
    "128K": {"label": "128K", "monthly": 25, "annual": 250, "cycles": 3300, "limit": 1500, "desks": 3,
             "note": "a game a week"},
    "128K+": {"label": "128K+", "monthly": 50, "annual": 500, "cycles": 7000, "limit": 2500, "desks": 5,
              "note": "for every day"},
}
BILLING = ("monthly", "annual")
ROLLOVER_MONTHS = 1             # an unused allowance carries over this many months, then expires
PAYING = ("active", "trialing")  # subscription states whose allowance is given
GRACE_S = 3 * DAY               # a plan's other perks last this long past its paid period, while a renewal is paid

CARD_FEE = (0.02, 0.20)         # what a card payment costs in £, Stripe UK with a mix of UK and other cards
USD_PER_GBP = 1.27              # for the admin's margins: model costs are in dollars, packs in pounds

# Roughly what each kind of request costs, for the estimate shown before sending (cycles, low-high).
# Set at a 3x markup and scaled to the 5x card (2027-02): the work is the same, each cycle buys less of it.
BANDS = {
    "tweak": (8, 100, "a small change"),
    "fix": (50, 330, "a fix"),
    "feature": (150, 530, "something new in the program"),
    "program": (500, 2000, "a new program"),
    "picture": (250, 1170, "a picture"),
}

# Where a request's cycles went, by the tools it used.
SPENT_ON = {"Write": "writing", "Edit": "writing", "run_program": "testing", "read_screen": "testing",
            "screenshot": "testing", "press_keys": "testing", "play_test": "testing", "type_text": "testing",
            "debug_program": "debugging", "assemble": "assembling"}
SIZES = ((100, "Sketch"), (500, "Program"), (1500, "Game"), (math.inf, "Epic"))


def add_months(t: float, n: int) -> float:
    """``t`` moved on ``n`` calendar months (UTC), the day kept or, in a shorter month, its last day."""
    g = time.gmtime(t)
    month0 = g.tm_mon - 1 + n
    year, month = g.tm_year + month0 // 12, month0 % 12 + 1
    day = min(g.tm_mday, calendar.monthrange(year, month)[1])
    return calendar.timegm((year, month, day, g.tm_hour, g.tm_min, g.tm_sec)) + (t % 1)


def month_of(anchor: float, t: float) -> int:
    """Which month of a subscription started at ``anchor`` the time ``t`` falls in (0 = the first)."""
    g, a = time.gmtime(t), time.gmtime(anchor)
    n = max(0, (g.tm_year - a.tm_year) * 12 + g.tm_mon - a.tm_mon + 1)
    while n > 0 and add_months(anchor, n) > t:
        n -= 1
    return n


def plan_of(state: dict | None, now: float | None = None) -> dict:
    """The plan a person's subscription (plan.json, see subscriptions.py) gives them now: the free plan unless it
    names one, is in good standing (``status`` in PAYING) and is paid up (``paid_until``, with GRACE_S for a
    renewal on its way); ``id`` is the plan's key."""
    state = state or {}
    name, t = state.get("plan"), time.time() if now is None else now
    if name in PLANS and name != FREE_PLAN and state.get("status") in PAYING \
            and t < float(state.get("paid_until") or 0) + GRACE_S:
        return {"id": name, **PLANS[name]}
    return {"id": FREE_PLAN, **PLANS[FREE_PLAN]}


def size_of(cycles: float) -> str:
    """A project's size class by the cycles spent on it."""
    return next(name for top, name in SIZES if cycles < top)


def spent_on(tools: list[str], cycles: float) -> dict[str, float]:
    """Share a request's cycles out over what it did, by its tool calls; without any, it was thinking."""
    counted = [SPENT_ON.get(t, "thinking") for t in tools] or ["thinking"]
    return {kind: round(cycles * counted.count(kind) / len(counted), 2) for kind in sorted(set(counted))}


class RateCard:
    """One version of the price list: cycles per million tokens, by class of model and kind of token."""

    def __init__(self, data: dict) -> None:
        self.data = data
        self.version = data["version"]
        self.classes = data["classes"]
        self.cycle_usd = float(data.get("cycle_usd", 0.01))
        self.markup = float(data.get("markup", 3.0))
        self.floor = float(data.get("floor", 2.2))
        self.minimum = int(data.get("minimum_charge", 1))
        self.default = data.get("default") or max(self.classes, key=lambda c: self.classes[c]["cycles"]["output"])

    @classmethod
    def load(cls, path: Path = RATES) -> RateCard:
        return cls(json.loads(path.read_text(encoding="utf-8")))

    def class_of(self, model: str) -> str:
        """The class a model id is priced in. An id no class names is priced as the dearest default,
        so a new model is never sold below cost before a card for it is published."""
        name = model.lower()
        for key, spec in self.classes.items():
            if any(fnmatch.fnmatch(name, f"*{pattern}*") for pattern in spec.get("match", [])):
                return key
        return self.default

    def long_over(self, model: str) -> int | None:
        """The prompt length (tokens) above which a call to this model costs its class's ``long`` rates
        (Haiku 5.5: 100,000); None for a class with one price."""
        long = self.classes[self.class_of(model)].get("long")
        return int(long["over"]) if long else None

    def _sum(self, models: dict[str, dict], table: str) -> float:
        """Usage x one table of the card ("cycles" or "vendor"). A model's counts are all its tokens; ``long``
        among them says how many of those were in calls with a prompt over the class's limit."""
        total = 0.0
        for model, used in models.items():
            spec = self.classes[self.class_of(model)]
            long = (used.get("long") or {}) if spec.get("long") else {}
            for kind in TOKEN_KINDS:
                count = float(used.get(kind) or 0)
                dear = min(count, float(long.get(kind) or 0))
                total += (count - dear) * spec[table][kind]
                if dear:
                    total += dear * spec["long"][table][kind]
        return total / 1e6

    def cycles(self, models: dict[str, dict]) -> float:
        """The exact price of some usage, {model id: {token kind: count}}; not rounded."""
        return self._sum(models, "cycles")

    def vendor_usd(self, models: dict[str, dict]) -> float:
        """What the same usage costs us at the vendor prices on the card."""
        return self._sum(models, "vendor")

    def charge(self, models: dict[str, dict]) -> int:
        """What a finished request is charged: whole cycles, rounded up, with the minimum charge."""
        exact = self.cycles(models)
        return max(self.minimum, math.ceil(exact - 1e-9)) if exact > 0 else 0

    def check(self) -> list[str]:
        """Problems with the card: a class whose cycles do not keep the floor markup over its vendor price."""
        out = []
        rates = [(key, spec) for key, spec in self.classes.items()]
        rates += [(f"{key} (long prompts)", spec["long"]) for key, spec in self.classes.items() if spec.get("long")]
        for key, spec in rates:
            for kind in TOKEN_KINDS:
                vendor, cycles = spec["vendor"][kind], spec["cycles"][kind]
                if vendor and cycles * self.cycle_usd / vendor < self.floor - 1e-9:
                    out.append(f"{key} {kind}: {cycles} cycles is a markup of {cycles * self.cycle_usd / vendor:.2f}, "
                               f"below the floor of {self.floor}")
        return out


_card: RateCard | None = None


def card() -> RateCard:
    global _card
    if _card is None:
        _card = RateCard.load()
    return _card


def stamp(t: float | None = None) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() if t is None else t))


class Wallet:
    """One person's cycles: their ledger.jsonl, read into grants with what is left of each.

    Holds (cycles set aside for requests at work) live only in memory: a restart lets them go,
    and the requests they were for stop with it.
    """

    _locks: dict[str, threading.RLock] = {}
    _holds: dict[str, dict[str, int]] = {}
    _parsed: dict[str, tuple[tuple[int, int], list[dict]]] = {}   # path -> ((mtime_ns, size), entries)
    _shared = threading.Lock()

    def __init__(self, home: Path, *, carried_usd: float | None = None, now=time.time) -> None:
        self.home = home
        self.path = home / "ledger.jsonl"
        self.now = now
        with Wallet._shared:
            self.lock = Wallet._locks.setdefault(str(home), threading.RLock())
            self.holds = Wallet._holds.setdefault(str(home), {})
        with self.lock:
            if not self.path.exists():
                self._open(carried_usd)

    # -- the ledger -----------------------------------------------------------------

    def _write(self, entry: dict) -> dict:
        entry = {"at": stamp(self.now()), **entry}
        self.home.mkdir(parents=True, exist_ok=True)
        with open(self.path, "a", encoding="utf-8") as ledger:
            ledger.write(json.dumps(entry) + "\n")
        return entry

    def entries(self) -> list[dict]:
        """Every entry of the ledger. Read again only when the file has changed (it is asked for on every
        frame of the page's event stream); the entries are shared, so do not change them."""
        try:
            stat = self.path.stat()
        except OSError:
            return []
        mark = (stat.st_mtime_ns, stat.st_size)
        cached = Wallet._parsed.get(str(self.path))
        if cached and cached[0] == mark:
            return list(cached[1])
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        out = []
        for line in lines:
            try:
                out.append(json.loads(line))
            except ValueError:
                pass                        # a line cut short by a crash
        Wallet._parsed[str(self.path)] = (mark, out)
        return list(out)

    def _open(self, carried_usd: float | None) -> None:
        """A first ledger: the welcome grant, or what was left of the old dollar budget, carried over.

        Dollars of the old budget were what requests cost us, so they carry over at what that
        cost now sells for (the markup), keeping what a person can do with them the same.
        """
        if carried_usd is None:
            self.grant(WELCOME, "welcome", days=FREE_DAYS, note="Welcome")
        elif carried_usd > 0:
            cycles = round(carried_usd * card().markup / card().cycle_usd)
            self.grant(cycles, "carried", note=f"Carried over from your ${carried_usd:.2f} budget")
        else:
            self._write({"kind": "opened"})

    def grants(self) -> list[dict]:
        """Every grant with what is left of it (``left``) after the charges and refunds drawn on it."""
        grants: dict[str, dict] = {}
        for entry in self.entries():
            kind = entry.get("kind")
            if kind == "grant":
                grants[entry["id"]] = {**entry, "left": entry["cycles"]}
            elif kind in ("charge", "refund", "revoke"):
                sign = 1 if kind == "refund" else -1
                for gid, n in (entry.get("draws") or {}).items():
                    if gid in grants:
                        grants[gid]["left"] += sign * n
        return list(grants.values())

    def _usable(self, grants: list[dict]) -> list[dict]:
        """The grants that can still be spent, soonest to expire first (those that never do, last)."""
        now = self.now()
        live = [g for g in grants if g["left"] > 0 and (g.get("expires") is None or g["expires"] > now)]
        return sorted(live, key=lambda g: (g.get("expires") is None, g.get("expires") or 0, g["at"]))

    def balance(self) -> int:
        with self.lock:
            return sum(g["left"] for g in self._usable(self.grants()))

    def available(self) -> int:
        """The balance less what requests at work are holding."""
        with self.lock:
            return self.balance() - sum(self.holds.values())

    # -- grants ---------------------------------------------------------------------

    def grant(self, cycles: int, source: str, *, days: float | None = None, until: float | None = None,
              note: str = "", **extra) -> dict:
        """Add cycles: a pack bought (``source`` "pack"), a reward, a welcome, an admin's grant...
        It expires after ``days``, or at the time ``until``, or (neither) never."""
        cycles = int(cycles)
        if cycles <= 0:
            raise ValueError("A grant must be at least one cycle.")
        with self.lock:
            expires = until if until else (self.now() + days * DAY if days else None)
            return self._write({"kind": "grant", "id": uuid.uuid4().hex[:12], "source": source, "cycles": cycles,
                                "expires": expires, "note": note, **extra})

    @staticmethod
    def _time(entry: dict) -> float:
        try:
            return calendar.timegm(time.strptime(entry["at"], "%Y-%m-%dT%H:%M:%SZ"))
        except (KeyError, ValueError):
            return 0.0

    def free_since(self) -> float | None:
        """When the person's current free period began: their welcome (or first entry), or their last welcome back."""
        entries = self.entries()
        opened = [self._time(e) for e in entries if e.get("kind") == "grant" and e.get("source") in OPENS_FREE]
        return max(opened) if opened else (self._time(entries[0]) if entries else None)

    def free_until(self) -> float | None:
        """When the free period ends; None if there is none (no ledger)."""
        since = self.free_since()
        return add_months(since, FREE_MONTHS) if since is not None else None

    def comeback(self, sub: dict | None = None) -> dict | None:
        """A welcome back, once the free period is over, for someone who has made no request for COMEBACK_MONTHS,
        or whose plan (``sub``, their plan.json) ended that long ago and who has not taken one since. It opens
        another free period. None when they are not due one."""
        now = self.now()
        with self.lock:
            since = self.free_since()
            if since is None or now < add_months(since, FREE_MONTHS):
                return None
            used = [self._time(e) for e in self.entries() if e.get("kind") == "charge"]
            away = now >= add_months(max(used + [since]), COMEBACK_MONTHS)
            ended = float((sub or {}).get("paid_until") or 0)
            lapsed = (sub and ended > since and plan_of(sub, now)["id"] == FREE_PLAN
                      and now >= add_months(ended, COMEBACK_MONTHS))
            if not (away or lapsed):
                return None
            return self.grant(WELCOME, "comeback", days=FREE_DAYS, note="Welcome back",
                              why="away" if away else "plan ended")

    def weekly(self) -> dict | None:
        """This week's free cycles, once a week (weeks start Monday 00:00 UTC), lasting until the week ends.

        Not saved up: what is left at the end of the week goes, and the next week starts again from WEEKLY.
        Only in a free period (see FREE_MONTHS).
        """
        if WEEKLY <= 0:
            return None
        until = self.free_until()
        if until is None or self.now() >= until:
            return None
        now = self.now()
        week = week_of(now)
        with self.lock:
            if any(g.get("source") == "weekly" and g.get("week") == week for g in self.grants()):
                return None
            days = int(now // DAY)
            end = (days - (days + 3) % 7 + 7) * DAY          # next Monday 00:00 UTC (1 Jan 1970 was a Thursday)
            return self.grant(WEEKLY, "weekly", days=(end - now) / DAY, note="This week's free cycles", week=week)

    def allowance(self, sub: dict | None) -> dict | None:
        """This month's cycles of a subscription (``sub``, the person's plan.json), once a month.

        Months are counted from the subscription's ``anchor``; a month's cycles are given only while it is
        paid for (``paid_until``, moved on by each paid invoice) and the subscription is in good standing.
        A month is keyed by the subscription and its number, so asking again adds nothing, and moving up to a
        bigger plan part-way through a month adds the difference. The cycles last until ROLLOVER_MONTHS after
        the month ends. None when nothing is due.
        """
        plan = plan_of(sub, self.now())
        if not plan["cycles"] or not sub:
            return None
        now, anchor = self.now(), float(sub.get("anchor") or 0)
        if not anchor or now < anchor or now >= float(sub.get("paid_until") or 0):
            return None
        n = month_of(anchor, now)
        key = f"{sub.get('id') or 'plan'}:{int(anchor)}:{n}"
        with self.lock:
            given = sum(g["cycles"] for g in self.grants() if g.get("source") == "plan" and g.get("month") == key)
            short = plan["cycles"] - given
            if short <= 0:
                return None
            note = f"{plan['label']} plan: this month's cycles" if not given else f"{plan['label']} plan: the rest of this month's cycles"
            return self.grant(short, "plan", until=add_months(anchor, n + 1 + ROLLOVER_MONTHS), note=note,
                              plan=plan["id"], month=key)

    def buy(self, pack: str, payment: str = "", **paid) -> dict | None:
        """Add a pack's cycles. With ``payment`` (a Stripe Checkout Session id) only once: None if that
        payment already added them. ``paid`` (payment_intent, amount...) is kept with the grant."""
        spec = PACKS[pack]
        with self.lock:
            if payment and self.bought_with(payment):
                return None
            extra = {"payment": payment, **paid} if payment else {}
            return self.grant(spec["cycles"], "pack", note=f"{spec['label']} pack", pack=pack, price=spec["price"],
                              currency=CURRENCY, **extra)

    def bought_with(self, payment: str) -> dict | None:
        """The grant a payment (Checkout Session or payment intent id) added, if it did."""
        return next((e for e in self.entries() if e.get("kind") == "grant" and payment
                     and payment in (e.get("payment"), e.get("payment_intent"))), None)

    def revoke(self, grant_id: str, share: float, why: str, **extra) -> dict | None:
        """Take back ``share`` of a bought grant's cycles (a refund or dispute): as much of it as is not spent.

        Shares add up across calls (a second partial refund takes back the difference), and nothing is
        taken back twice. Spent cycles are not clawed from other grants: the balance never goes below zero.
        """
        with self.lock:
            grant = next((g for g in self.grants() if g["id"] == grant_id), None)
            if grant is None:
                return None
            taken = sum(e["draws"].get(grant_id, 0) for e in self.entries() if e.get("kind") == "revoke")
            wanted = math.floor(grant["cycles"] * min(1.0, max(0.0, share))) - taken
            n = min(wanted, grant["left"])
            if n <= 0:
                return None
            return self._write({"kind": "revoke", "id": uuid.uuid4().hex[:12], "cycles": n, "draws": {grant_id: n},
                                "why": why, "of": grant_id, **extra})

    # -- requests -------------------------------------------------------------------

    def hold(self, key: str, limit: int = REQUEST_LIMIT) -> int:
        """Set cycles aside for a request about to start: the limit, or as many as there are. 0 = none to hold."""
        with self.lock:
            self.holds.pop(key, None)
            amount = max(0, min(int(limit), self.available()))
            if amount:
                self.holds[key] = amount
            return amount

    def release(self, key: str) -> None:
        with self.lock:
            self.holds.pop(key, None)

    def settle(self, key: str, cycles: int, entry: dict) -> dict:
        """Charge a finished request (at most what was held for it) and let the hold go.

        ``entry`` describes it (request, project, card, tokens...) and is kept with the charge.
        """
        with self.lock:
            held = self.holds.pop(key, None)
            wanted = max(0, int(cycles))
            charged = min(wanted, held if held is not None else self.available())
            draws, left = {}, charged
            for g in self._usable(self.grants()):
                if left <= 0:
                    break
                take = min(left, g["left"])
                draws[g["id"]] = take
                left -= take
            charged -= left                 # the grants ran short (a hold was lost): charge what there was
            return self._write({"kind": "charge", "id": uuid.uuid4().hex[:12], "cycles": charged,
                                "priced": wanted, "draws": draws, **entry})

    def refund(self, charge_id: str, *, share: float = 1.0, why: str = "") -> dict | None:
        """Give back a share of a charge, to the grants it was drawn from."""
        with self.lock:
            entries = self.entries()
            charge = next((e for e in entries if e.get("kind") == "charge" and e.get("id") == charge_id), None)
            if charge is None or any(e.get("kind") == "refund" and e.get("of") == charge_id for e in entries):
                return None
            back = {gid: math.floor(n * share) for gid, n in charge.get("draws", {}).items()}
            back = {gid: n for gid, n in back.items() if n > 0}
            if not back:
                return None
            return self._write({"kind": "refund", "of": charge_id, "cycles": sum(back.values()), "draws": back,
                                "why": why, "project": charge.get("project")})

    # -- what the page and the admin see ------------------------------------------------

    def summary(self, limit: int = REQUEST_LIMIT) -> dict:
        """The person's view: balance, what is held, what is free and when it goes, the packs.
        ``limit`` is what one request may use (their plan's)."""
        with self.lock:
            usable = self._usable(self.grants())
            balance = sum(g["left"] for g in usable)
            bought = sum(g["left"] for g in usable if g.get("expires") is None)
            plan = sum(g["left"] for g in usable if g.get("source") == "plan")
            soonest = next((g for g in usable if g.get("expires") is not None), None)
            held = sum(self.holds.values())
            free_until = self.free_until()
            return {"balance": balance, "available": balance - held, "held": held, "bought": bought,
                    "free": balance - bought - plan, "plan_cycles": plan,
                    "expiring": {"cycles": soonest["left"], "at": soonest["expires"], "source": soonest["source"]}
                    if soonest else None,
                    "limit": limit, "weekly": WEEKLY if free_until and self.now() < free_until else 0,
                    "free_until": free_until,
                    "packs": [{"id": k, **v} for k, v in PACKS.items()],
                    "plans": [{"id": k, **v} for k, v in PLANS.items()]}

    def history(self, count: int = 100) -> list[dict]:
        """The ledger, newest first, as the wallet page lists it."""
        return [{k: v for k, v in e.items() if k not in ("draws", "models", "tokens")}
                for e in self.entries()[-count:]][::-1]
