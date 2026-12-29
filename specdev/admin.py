"""Looking after the people who use the hosted workbench: who they are, what they have spent, and
inviting, crediting and suspending them. Used by the admin page (static/admin.html) through server.py.

Each person's folder (DATA/<their Cognito id>) holds:
    person.json    their address, when they were first and last seen, whether they are suspended
    account.json   what they have been granted and what they have spent (see workspaces.Workspace)
    log.jsonl      every request, top-up and grant, with its cost
Invitations and the Cognito side of suspending go through the user pool; on your own machine there
is no pool, and the one person ("local") is shown with what can be known without it.
"""

from __future__ import annotations

import calendar
import json
import re
import threading
import time
from pathlib import Path

PERSON_ID = re.compile(r"[0-9a-f-]{36}|local")
EMAIL = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")
MAX_GRANT = 100000                      # cycles at a time
SEEN_EVERY_S = 300                      # how often "last seen" is written while someone is active

_locks: dict[str, threading.Lock] = {}
_locks_lock = threading.Lock()


def lock_for(home: Path) -> threading.Lock:
    """One lock per person's folder, shared by everything that changes their account or record."""
    with _locks_lock:
        return _locks.setdefault(str(home), threading.Lock())


def _read(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def person(home: Path) -> dict:
    return _read(home / "person.json", {})


def update_person(home: Path, **changes) -> dict:
    with lock_for(home):
        record = {**person(home), **changes}
        (home / "person.json").write_text(json.dumps(record), encoding="utf-8")
        return record


def seen(home: Path, email: str) -> None:
    """Note that someone used the workbench (not more often than every few minutes)."""
    record, now = person(home), time.time()
    if record.get("email") != email or now - record.get("last", 0) > SEEN_EVERY_S:
        update_person(home, email=email, first=record.get("first", now), last=now)


def suspended(home: Path) -> bool:
    return bool(person(home).get("suspended"))


def log_tail(home: Path, count: int = 50) -> list[dict]:
    try:
        lines = (home / "log.jsonl").read_text(encoding="utf-8").splitlines()[-count:]
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            out.append(json.loads(line))
        except ValueError:
            pass
    return out[::-1]


def summary(home: Path, account: dict | None) -> dict:
    """One person as the admin page lists them."""
    from . import subscriptions

    record = person(home)
    requests = [e for e in log_tail(home, 100000) if "request" in e]
    projects = home / "projects"
    return {"id": home.name, "email": record.get("email"), "first": record.get("first"), "last": record.get("last"),
            "suspended": bool(record.get("suspended")), "account": account,
            "plan": subscriptions.view(subscriptions.read(home)),
            "requests": len(requests), "last_request": requests[0].get("at") if requests else None,
            "projects": sum(1 for p in projects.iterdir() if p.is_dir()) if projects.is_dir() else 0}


class Pool:
    """The Cognito user pool, for the parts of this that need it."""

    def __init__(self, pool_id: str, client=None) -> None:
        self.pool_id, self._client = pool_id, client

    def _cognito(self):
        if self._client is None:
            import boto3

            self._client = boto3.client("cognito-idp", region_name=self.pool_id.split("_")[0])
        return self._client

    def users(self) -> dict[str, dict]:
        """Everyone in the pool by their id: address, whether they can sign in, their state, when invited."""
        out = {}
        for page in self._cognito().get_paginator("list_users").paginate(UserPoolId=self.pool_id):
            for user in page["Users"]:
                attributes = {a["Name"]: a["Value"] for a in user.get("Attributes", [])}
                created = user.get("UserCreateDate")
                out[attributes.get("sub", user["Username"])] = {
                    "email": attributes.get("email"), "enabled": user.get("Enabled", True),
                    "status": user.get("UserStatus"), "invited": created.timestamp() if hasattr(created, "timestamp") else None}
        return out

    def invite(self, email: str) -> None:
        self._cognito().admin_create_user(
            UserPoolId=self.pool_id, Username=email, DesiredDeliveryMediums=["EMAIL"],
            UserAttributes=[{"Name": "email", "Value": email}, {"Name": "email_verified", "Value": "true"}])

    def enable(self, user_id: str, on: bool) -> None:
        call = self._cognito().admin_enable_user if on else self._cognito().admin_disable_user
        call(UserPoolId=self.pool_id, Username=user_id)


def people(data: Path, pool: Pool | None, account) -> list[dict]:
    """Everyone with a folder here, and everyone invited who has not signed in yet; most recently seen first.

    ``account(home)`` gives a person's budget (or None where there are none).
    """
    listed = {}
    if data.is_dir():
        for home in data.iterdir():
            if home.is_dir() and PERSON_ID.fullmatch(home.name):
                listed[home.name] = summary(home, account(home))
    if pool is not None:
        for user_id, user in pool.users().items():
            entry = listed.setdefault(user_id, {"id": user_id, "email": user["email"], "first": None, "last": None,
                                                "suspended": False, "account": None, "requests": 0,
                                                "last_request": None, "projects": 0})
            entry["email"] = entry["email"] or user["email"]
            entry.update(enabled=user["enabled"], status=user["status"], invited=user["invited"])
    return sorted(listed.values(), key=lambda p: p.get("last") or p.get("invited") or 0, reverse=True)


# -- the dashboard ---------------------------------------------------------------------------
# Everything is worked out from what is already kept: each person's log.jsonl (every request,
# with when it ended, how long it took, what it cost and, from now on, its tokens by kind and by
# model), person.json and their projects' project.json. Days are UTC.

DAY = 86400
TOKEN_KINDS = ("input", "cache_read", "cache_write", "output")


def family(model: str) -> str:
    """A model id as the dashboard groups it: Haiku, Sonnet, Opus (any version), else the id itself."""
    for name in ("haiku", "sonnet", "opus", "fable"):
        if name in model.lower():
            return name.capitalize()
    return model


def _requests(home: Path) -> list[dict]:
    out = []
    try:
        lines = (home / "log.jsonl").read_text(encoding="utf-8").splitlines()
    except OSError:
        return out
    for line in lines:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if "request" not in entry or "cost" not in entry:
            continue
        try:
            end = calendar.timegm(time.strptime(entry["at"], "%Y-%m-%dT%H:%M:%SZ"))
        except (KeyError, ValueError):
            continue
        out.append({**entry, "end": end, "start": end - float(entry.get("seconds") or 0)})
    return out


def stats(data: Path, now: float | None = None, days: int = 90) -> dict:
    """The admin dashboard's figures, for everyone with a folder under ``data``."""
    now = now or time.time()
    today = int(now // DAY)
    first_day = today - days + 1
    people, requests, projects = [], [], []
    if data.is_dir():
        for home in sorted(data.iterdir()):
            if not (home.is_dir() and PERSON_ID.fullmatch(home.name)):
                continue
            record = person(home)
            mine = _requests(home)
            for r in mine:
                r["person"] = home.name
            requests += mine
            people.append({"id": home.name, "email": record.get("email") or home.name, "first": record.get("first"),
                           "last": record.get("last"), "requests": len(mine), "cost": round(sum(r["cost"] for r in mine), 4),
                           "cost_30": round(sum(r["cost"] for r in mine if r["end"] > now - 30 * DAY), 4)})
            asked = {}
            for r in mine:
                if r.get("project"):
                    asked.setdefault(r["project"], []).append(r)
            for meta_file in sorted((home / "projects").glob("*/project.json")):
                meta = _read(meta_file, {})
                done = asked.get(meta_file.parent.name, [])
                projects.append({"id": meta_file.parent.name, "person": record.get("email") or home.name,
                                 "name": meta.get("name", "?"), "cost": round(float(meta.get("cost") or 0), 4),
                                 "requests": len(done) or None, "updated": meta.get("updated"),
                                 "turns": sum(int(r.get("turns") or 0) for r in done) or None})

    # Day by day: cost, requests, people who asked for something, agent time, failures, tokens by kind.
    series = {key: [0.0] * days for key in ("cost", "requests", "seconds", "failed", "input", "cache_read",
                                            "cache_write", "output", "calls_lead", "calls_coder")}
    by_model: dict[str, dict] = {}
    active = [set() for _ in range(days)]
    for r in requests:
        d = int(r["end"] // DAY) - first_day
        if 0 <= d < days:
            series["cost"][d] += r["cost"]
            series["requests"][d] += 1
            series["seconds"][d] += float(r.get("seconds") or 0)
            series["failed"][d] += bool(r.get("failed"))
            for kind, count in (r.get("tokens") or {}).items():
                if kind in series:
                    series[kind][d] += count
            calls = r.get("calls") or {}
            series["calls_lead"][d] += calls.get("lead", 0)
            series["calls_coder"][d] += calls.get("coder", 0)
            for model, spent in (r.get("models") or {}).items():
                m = by_model.setdefault(family(model), {"cost": [0.0] * days, "tokens": [0] * days})
                m["cost"][d] += float(spent.get("cost") or 0)
                m["tokens"][d] += sum(int(spent.get(kind) or 0) for kind in TOKEN_KINDS)
            active[d].add(r["person"])
    series = {key: [round(v, 4) for v in values] for key, values in series.items()}
    series["active"] = [len(a) for a in active]
    series["days"] = [time.strftime("%Y-%m-%d", time.gmtime((first_day + i) * DAY)) for i in range(days)]

    # Time: minutes the service was up, emulators ran, agents worked, desks were open (server.count_minute).
    usage = _read(data / "usage.json", {})
    for key in ("service", "fuse", "agent", "desks"):
        series[key + "_hours"] = [round(usage.get(day, {}).get(key, 0) / 60, 2) for day in series["days"]]
    weeks = []
    monday = today - (today + 3) % 7                  # day 0 (1970-01-01) was a Thursday
    for w in range(11, -1, -1):
        start = monday - 7 * w
        span = [time.strftime("%Y-%m-%d", time.gmtime((start + i) * DAY)) for i in range(7)]
        weeks.append({"week": span[0], **{key: round(sum(usage.get(day, {}).get(key, 0) for day in span) / 60, 1)
                                           for key in ("service", "fuse", "agent", "desks")}})
    usage_hours = lambda key, span=None: round(sum(v.get(key, 0) for day, v in usage.items() if isinstance(v, dict)
                                             and (span is None or day >= time.strftime("%Y-%m-%d", time.gmtime(now - span * DAY))))
                                         / 60, 1)
    fuse_people: dict[str, int] = {}
    for v in usage.values():
        for who, minutes in (v.get("fuse_by_person") or {}).items() if isinstance(v, dict) else ():
            fuse_people[who] = fuse_people.get(who, 0) + minutes

    # Concurrency: the most requests running at once in each hour of the last 14 days.
    hours = 14 * 24
    first_hour = int(now // 3600) - hours + 1
    edges = sorted([(r["start"], 1) for r in requests] + [(r["end"], -1) for r in requests])
    peak, running, i = [0] * hours, 0, 0
    for h in range(hours):
        top = (first_hour + h + 1) * 3600
        best = running
        while i < len(edges) and edges[i][0] < top:
            running += edges[i][1]
            best = max(best, running)
            i += 1
        if (first_hour + h) * 3600 > now:
            break
        peak[h] = max(best, 0)

    # When people work: requests by weekday (Monday first) and hour, all time.
    week = [[0] * 24 for _ in range(7)]
    for r in requests:
        t = time.gmtime(r["start"])
        week[t.tm_wday][t.tm_hour] += 1

    def window(span: int) -> list[dict]:
        return [r for r in requests if r["end"] > now - span * DAY]

    costs = sorted(r["cost"] for r in requests)
    pick = lambda q: round(costs[min(len(costs) - 1, int(q * len(costs)))], 4) if costs else 0
    tools: dict[str, int] = {}
    models: dict[str, dict] = {}
    for r in requests:
        for name in r.get("tools") or []:
            tools[name] = tools.get(name, 0) + 1
        recent = {span: r["end"] > now - span * DAY for span in (7, 30)}
        for model, spent in (r.get("models") or {}).items():
            m = models.setdefault(family(model), {"cost": 0.0, "requests": 0, "cost_7": 0.0, "cost_30": 0.0,
                                                  "tokens_7": 0, "tokens_30": 0, "ids": [],
                                                  **{kind: 0 for kind in TOKEN_KINDS}})
            cost, tokens = float(spent.get("cost") or 0), sum(int(spent.get(kind) or 0) for kind in TOKEN_KINDS)
            m["cost"] += cost
            m["requests"] += 1
            for kind in TOKEN_KINDS:
                m[kind] += int(spent.get(kind) or 0)
            for span in (7, 30):
                if recent[span]:
                    m[f"cost_{span}"] += cost
                    m[f"tokens_{span}"] += tokens
            if model not in m["ids"]:
                m["ids"].append(model)
    for m in models.values():
        for key in ("cost", "cost_7", "cost_30"):
            m[key] = round(m[key], 4)
    seen = [p for p in people if p.get("last")]
    return {
        "now": now,
        "totals": {
            "cost": round(sum(costs), 4), "requests": len(requests),
            "cost_7": round(sum(r["cost"] for r in window(7)), 4), "cost_30": round(sum(r["cost"] for r in window(30)), 4),
            "requests_7": len(window(7)), "requests_30": len(window(30)),
            "failed_30": sum(bool(r.get("failed")) for r in window(30)),
            "median_cost": pick(0.5), "p90_cost": pick(0.9), "max_cost": pick(1.0),
            "median_seconds": sorted(float(r.get("seconds") or 0) for r in requests)[len(requests) // 2] if requests else 0,
            "people": len(people), "active_7": len({r["person"] for r in window(7)}),
            "active_30": len({r["person"] for r in window(30)}),
            "new_30": sum(1 for p in seen if (p.get("first") or 0) > now - 30 * DAY),
            "peak_14": max(peak) if peak else 0,
            "uptime": usage_hours("service"), "uptime_7": usage_hours("service", 7), "uptime_30": usage_hours("service", 30),
            "fuse": usage_hours("fuse"), "fuse_7": usage_hours("fuse", 7), "agent": usage_hours("agent"), "agent_7": usage_hours("agent", 7),
            "counting_since": min((day for day in usage if isinstance(usage[day], dict)), default=None),
            "calls_90": int(sum(series["calls_lead"]) + sum(series["calls_coder"])),
            "calls_30": int(sum(series["calls_lead"][-30:]) + sum(series["calls_coder"][-30:])),
            "calls_coder_30": int(sum(series["calls_coder"][-30:])),
        },
        "weeks": weeks,
        "by_model": {name: {"cost": [round(v, 4) for v in m["cost"]], "tokens": m["tokens"]} for name, m in by_model.items()},
        "fuse_by_person": {who: round(minutes / 60, 1) for who, minutes in fuse_people.items()},
        "series": series,
        "concurrency": {"first_hour": first_hour * 3600, "peak": peak},
        "week": week,
        "projects": sorted(projects, key=lambda p: -p["cost"]),
        "people": sorted(people, key=lambda p: -p["cost"]),
        "tools": dict(sorted(tools.items(), key=lambda kv: -kv[1])),
        "models": models,
    }


# -- cycles: the price side of the dashboard ---------------------------------------------------
# What people were charged against what it cost, by class of model; what is owed (bought cycles
# not yet spent, which are paid for and never expire); what was given away and refunded.

def pricing(data: Path, now: float | None = None, days: int = 30) -> dict:
    from . import credits, subscriptions

    now = now or time.time()
    card = credits.card()
    since = now - days * DAY
    classes: dict[str, dict] = {key: {"label": spec.get("label", key), "cycles": 0.0, "cost": 0.0, "requests": 0}
                                for key, spec in card.classes.items()}
    totals = {"charged": 0, "priced": 0, "cost": 0.0, "requests": 0, "uncharged_cost": 0.0}
    sizes: list[int] = []
    owed = {"bought": 0, "free": 0, "plan": 0, "people": 0}
    subscribed: dict[str, dict[str, int]] = {}     # plan -> {"monthly": n, "annual": n, "gift": n}
    allowances = 0
    given = {"welcome": 0, "comeback": 0, "weekly": 0, "daily": 0, "reward": 0, "admin": 0, "carried": 0}
    bought = {"cycles": 0, "revenue": 0.0, "packs": {}}
    refunded = 0
    if data.is_dir():
        for home in sorted(data.iterdir()):
            if not (home.is_dir() and PERSON_ID.fullmatch(home.name)):
                continue
            state = subscriptions.read(home)
            plan = credits.plan_of(state, now)["id"]
            if plan != credits.FREE_PLAN:
                how = state.get("billing", "monthly") if state.get("source") == "stripe" else "gift"
                counts = subscribed.setdefault(plan, {"monthly": 0, "annual": 0, "gift": 0})
                counts[how] = counts.get(how, 0) + 1
            for r in _requests(home):
                if r["end"] <= since or "cycles" not in r:
                    continue
                totals["requests"] += 1
                totals["charged"] += int(r["cycles"])
                totals["priced"] += int(r.get("priced", r["cycles"]))
                totals["cost"] += float(r.get("cost") or 0)
                if not r["cycles"]:
                    totals["uncharged_cost"] += float(r.get("cost") or 0)
                sizes.append(int(r["cycles"]))
                for model, spent in (r.get("models") or {}).items():
                    c = classes.setdefault(card.class_of(model), {"label": model, "cycles": 0.0, "cost": 0.0, "requests": 0})
                    c["cycles"] += card.cycles({model: spent})
                    c["cost"] += float(spent.get("cost") or 0)
                    c["requests"] += 1
            if not (home / "ledger.jsonl").exists():
                continue
            wallet = credits.Wallet(home, now=lambda: now)
            usable = wallet._usable(wallet.grants())
            mine = sum(g["left"] for g in usable if g.get("expires") is None)
            owed["bought"] += mine
            owed["plan"] += sum(g["left"] for g in usable if g.get("source") == "plan")
            owed["free"] += sum(g["left"] for g in usable if g.get("expires") is not None and g.get("source") != "plan")
            owed["people"] += mine > 0
            for e in wallet.entries():
                try:
                    at = calendar.timegm(time.strptime(e["at"], "%Y-%m-%dT%H:%M:%SZ"))
                except (KeyError, ValueError):
                    continue
                if at <= since:
                    continue
                if e.get("kind") == "grant":
                    if e.get("source") == "pack":
                        bought["cycles"] += e["cycles"]
                        bought["revenue"] += float(e.get("price") or 0)
                        bought["packs"][e.get("pack")] = bought["packs"].get(e.get("pack"), 0) + 1
                    elif e.get("source") == "plan":
                        allowances += e["cycles"]
                    elif e.get("source") in given:
                        given[e["source"]] += e["cycles"]
                elif e.get("kind") == "refund":
                    refunded += e["cycles"]
    for c in classes.values():
        c["markup"] = round(c["cycles"] * card.cycle_usd / c["cost"], 2) if c["cost"] else None
        c["cycles"], c["cost"] = round(c["cycles"]), round(c["cost"], 4)
    revenue = totals["charged"] * card.cycle_usd
    markup = revenue / totals["cost"] if totals["cost"] else None
    # A pack's margin in £: its price, less the card fee, less what its cycles cost us at the markup actually realised.
    packs = []
    for key, spec in credits.PACKS.items():
        fee = spec["price"] * credits.CARD_FEE[0] + credits.CARD_FEE[1]
        cost = spec["cycles"] * card.cycle_usd / (markup or card.markup) / credits.USD_PER_GBP   # in £, as the price
        packs.append({"id": key, **spec, "fee": round(fee, 2), "cost": round(cost, 2),
                      "margin": round(spec["price"] - fee - cost, 2),
                      "margin_share": round((spec["price"] - fee - cost) / spec["price"], 3),
                      "sold": bought["packs"].get(key, 0)})
    # A plan's margin a month in £, if its whole allowance is spent: the month's share of the price, less the
    # card fee on each payment, less the cost of the cycles (unspent allowance expires, so this is the least).
    plans = []
    for key, spec in credits.PLANS.items():
        if not spec["cycles"]:
            continue
        cost = spec["cycles"] * card.cycle_usd / (markup or card.markup) / credits.USD_PER_GBP
        row = {"id": key, "label": spec["label"], "cycles": spec["cycles"], "cost": round(cost, 2),
               "people": subscribed.get(key, {})}
        for billing, months in (("monthly", 1), ("annual", 12)):
            price = spec[billing]
            fee = (price * credits.CARD_FEE[0] + credits.CARD_FEE[1]) / months
            margin = price / months - fee - cost
            row[billing] = {"price": price, "month": round(price / months, 2), "fee": round(fee, 2),
                            "margin": round(margin, 2), "margin_share": round(margin / (price / months), 3)}
        plans.append(row)
    sizes.sort()
    return {
        "card": {"version": card.version, "markup": card.markup, "floor": card.floor, "cycle_usd": card.cycle_usd,
                 "problems": card.check(),
                 "classes": {k: {"label": v.get("label", k), "match": v.get("match", []), "vendor": v["vendor"],
                                 "cycles": v["cycles"]} for k, v in card.classes.items()}},
        "days": days,
        "totals": {**totals, "cost": round(totals["cost"], 4), "uncharged_cost": round(totals["uncharged_cost"], 4),
                   "revenue": round(revenue, 2), "markup": round(markup, 2) if markup else None,
                   "median": sizes[len(sizes) // 2] if sizes else 0,
                   "p90": sizes[min(len(sizes) - 1, int(0.9 * len(sizes)))] if sizes else 0},
        "classes": classes,
        "owed": {**owed, "usd": round(owed["bought"] * card.cycle_usd, 2)},
        "given": {**given, "cost": round(sum(given.values()) * card.cycle_usd / card.markup, 2)},
        "refunded": refunded,
        "bought": {**bought, "revenue": round(bought["revenue"], 2)},
        "packs": packs,
        "plans": plans,
        "allowances": allowances,
    }
