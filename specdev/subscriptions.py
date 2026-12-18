"""Plans (credits.PLANS): what a person subscribes to, kept in their plan.json, and how Stripe's news changes it.

plan.json holds one subscription:

    {"plan": "48K", "billing": "monthly", "status": "active", "id": "sub_...", "customer": "cus_...",
     "anchor": 1767225600, "paid_until": 1769904000, "cancel_at_period_end": false, "updated": 1767225601,
     "source": "stripe"}

* ``status`` is Stripe's (active, past_due, canceled...); only a paying one gives the plan (credits.plan_of).
* ``anchor`` is when its months are counted from, ``paid_until`` the end of the last period paid for: only a
  paid invoice (or a Checkout Session that says it is paid) moves it on, so a month whose payment fails gives
  nothing. Credits.Wallet.allowance gives each month's cycles from these, once.
* ``updated`` is the time of the newest subscription event applied, so one that arrives late (the webhook's
  inbox is read in no particular order) cannot undo a newer one.

An admin can also give a plan for some months (``source`` "gift"), and without Stripe set up a person who may
add packs free can take a plan the same way.

Stripe's objects are read in both the shape of API versions before 2025-03-31 (``subscription.current_period_end``,
``invoice.subscription``) and after (the period on the subscription's item, ``invoice.parent.subscription_details``).

Standard library only.
"""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from pathlib import Path

from . import credits

FILE = "plan.json"
SUBSCRIPTION_EVENTS = ("customer.subscription.created", "customer.subscription.updated",
                       "customer.subscription.deleted")
INVOICE_EVENTS = ("invoice.paid",)
_lock = threading.Lock()


def lookup_key(plan: str, billing: str) -> str:
    """The lookup key of a plan's Stripe price: specdev-48k-month, specdev-128kplus-year."""
    return "specdev-" + plan.lower().replace("+", "plus") + ("-month" if billing == "monthly" else "-year")


def from_lookup_key(key: str) -> tuple[str, str] | None:
    """(plan, billing) for a lookup key made by lookup_key; None for anything else."""
    for plan in credits.PLANS:
        for billing in credits.BILLING:
            if key == lookup_key(plan, billing):
                return plan, billing
    return None


def read(home: Path) -> dict:
    """A person's subscription; {} when they have never had one."""
    try:
        state = json.loads((home / FILE).read_text(encoding="utf-8"))
        return state if isinstance(state, dict) else {}
    except (OSError, ValueError):
        return {}


def write(home: Path, state: dict) -> dict:
    home.mkdir(parents=True, exist_ok=True)
    part = home / (FILE + ".part")
    part.write_text(json.dumps(state, indent=1), encoding="utf-8")
    os.replace(part, home / FILE)
    return state


def change(home: Path, update) -> dict:
    """Read, change with ``update(state) -> state`` and write a person's plan.json, one change at a time."""
    with _lock:
        return write(home, update(read(home)))


def gift(home: Path, plan: str, months: int, *, now: float | None = None, why: str = "gift") -> dict:
    """Give a plan for ``months`` months from now (an admin's gift, or a plan taken free without Stripe).

    It replaces a gift, never a Stripe subscription that is paid up (that would stop its billing being followed).
    """
    if plan not in credits.PLANS or plan == credits.FREE_PLAN:
        raise ValueError(f"There is no plan {plan!r} to give.")
    if not 1 <= int(months) <= 24:
        raise ValueError("Give a plan for 1 to 24 months.")
    t = time.time() if now is None else now

    def update(state: dict) -> dict:
        if state.get("source") == "stripe" and state.get("status") in credits.PAYING and t < float(state.get("paid_until") or 0):
            raise ValueError("They pay for a plan through Stripe already: change it there.")
        return {"plan": plan, "billing": "monthly", "status": "active", "id": f"{why}-{uuid.uuid4().hex[:8]}",
                "anchor": t, "paid_until": credits.add_months(t, int(months)), "cancel_at_period_end": True,
                "updated": t, "source": why}
    return change(home, update)


def end_gift(home: Path) -> dict:
    """Stop a gift now (a Stripe subscription is stopped in Stripe). The cycles already given stay until they expire."""
    def update(state: dict) -> dict:
        if state.get("source") == "stripe":
            raise ValueError("That plan is paid through Stripe: cancel it there.")
        return {**state, "status": "canceled", "paid_until": min(time.time(), float(state.get("paid_until") or 0))} if state else state
    return change(home, update)


# -- Stripe's objects ---------------------------------------------------------------------------

def _price_plan(price) -> tuple[str, str] | None:
    """(plan, billing) of a Stripe price object (by its lookup key, or the plan in its metadata); None for an id."""
    if not isinstance(price, dict):
        return None
    found = from_lookup_key(price.get("lookup_key") or "")
    if found:
        return found
    meta = price.get("metadata") or {}
    if meta.get("plan") in credits.PLANS:
        interval = (price.get("recurring") or {}).get("interval")
        return meta["plan"], "annual" if interval == "year" else "monthly"
    return None


def person_of(thing: dict) -> str | None:
    """The person a subscription, invoice or Checkout Session is for, from the metadata we put on it."""
    for meta in (thing.get("metadata"),
                 (thing.get("subscription_details") or {}).get("metadata"),
                 ((thing.get("parent") or {}).get("subscription_details") or {}).get("metadata"),
                 (thing.get("subscription_data") or {}).get("metadata")):
        if meta and meta.get("person"):
            return meta["person"]
    if thing.get("object") == "checkout.session":
        return thing.get("client_reference_id")
    return None


def _id(value) -> str:
    """A Stripe reference that may be an id or an expanded object."""
    return value.get("id", "") if isinstance(value, dict) else (value or "")


def from_subscription(sub: dict) -> dict:
    """What a Stripe subscription says about the plan: plan, billing, status, ids, anchor, period end."""
    items = (sub.get("items") or {}).get("data") or []
    found = next((p for p in (_price_plan(i.get("price")) for i in items) if p), None)
    period_end = sub.get("current_period_end") or max((i.get("current_period_end") or 0 for i in items), default=0)
    out = {"id": sub.get("id", ""), "customer": _id(sub.get("customer")), "status": sub.get("status", ""),
           "anchor": sub.get("billing_cycle_anchor") or sub.get("start_date") or 0,
           "period_end": period_end, "cancel_at_period_end": bool(sub.get("cancel_at_period_end")), "source": "stripe"}
    if found:
        out["plan"], out["billing"] = found
    return out


def apply_subscription(home: Path, sub: dict, at: float, *, paid: bool = False) -> dict:
    """A subscription was made, changed or ended (event time ``at``). With ``paid`` (a Checkout Session that
    Stripe says is paid) its current period counts as paid for."""
    news = from_subscription(sub)

    def update(state: dict) -> dict:
        if state.get("id") and state["id"] != news["id"] and state.get("source") == "stripe" \
                and state.get("status") in credits.PAYING and news["status"] not in credits.PAYING:
            return state                            # an old subscription's news; a newer one is in force
        if state.get("id") == news["id"] and at < float(state.get("updated") or 0):
            return state                            # older than what we know
        fresh = state.get("id") != news["id"]
        out = {} if fresh else dict(state)
        if fresh and state.get("source") == "stripe":
            out["customer"] = state.get("customer", "")
        period_end = news.pop("period_end")
        out.update({k: v for k, v in news.items() if v not in ("", None) or k == "cancel_at_period_end"})
        out["updated"] = at
        if paid and period_end:
            out["paid_until"] = max(float(out.get("paid_until") or 0), float(period_end))
        out.setdefault("paid_until", 0)
        return out
    return change(home, update)


def invoice_subscription(invoice: dict) -> str:
    parent = ((invoice.get("parent") or {}).get("subscription_details") or {}).get("subscription")
    return _id(parent or invoice.get("subscription"))


def apply_invoice(home: Path, invoice: dict) -> dict | None:
    """A paid invoice of a subscription: the period it paid for is paid (``paid_until`` moves on)."""
    sub_id = invoice_subscription(invoice)
    if not sub_id or invoice.get("status") not in ("paid", None) and not invoice.get("paid"):
        return None
    lines = (invoice.get("lines") or {}).get("data") or []
    end = max(((ln.get("period") or {}).get("end") or 0 for ln in lines), default=0)
    start = min(((ln.get("period") or {}).get("start") or end for ln in lines), default=end)
    found = next((p for p in (_price_plan(ln.get("price") or (ln.get("pricing") or {}).get("price_details"))
                              for ln in lines) if p), None)
    if not end:
        return None

    def update(state: dict) -> dict:
        if state.get("id") not in (None, "", sub_id):
            if state.get("source") == "stripe" and state.get("status") in credits.PAYING \
                    and float(state.get("paid_until") or 0) >= end:
                return state                        # paid for another subscription that runs longer
            state = {"customer": state.get("customer", "")} if state.get("source") == "stripe" else {}
        out = dict(state)
        out.update({"id": sub_id, "source": "stripe", "customer": _id(invoice.get("customer")) or out.get("customer", "")})
        out.setdefault("status", "active")
        out.setdefault("anchor", start)
        out.setdefault("updated", 0)
        if found and "plan" not in out:
            out["plan"], out["billing"] = found
        out["paid_until"] = max(float(out.get("paid_until") or 0), float(end))
        return out
    return change(home, update)


def view(state: dict, now: float | None = None) -> dict:
    """The subscription as the page shows it."""
    t = time.time() if now is None else now
    plan = credits.plan_of(state, t)
    paid = plan["id"] != credits.FREE_PLAN
    until = float(state.get("paid_until") or 0)
    return {"plan": plan["id"], "billing": state.get("billing", "monthly") if paid else None,
            "status": state.get("status") if state else None,
            "renews": None if not paid or state.get("cancel_at_period_end") else until,
            "ends": until if paid and state.get("cancel_at_period_end") else None,
            "past_due": state.get("status") == "past_due",
            "manage": bool(state.get("customer")) and state.get("source") == "stripe",
            "gift": paid and state.get("source") != "stripe"}
