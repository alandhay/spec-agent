"""Make the plans (specdev/credits.py PLANS) in Stripe: a product for each and a monthly and a yearly price.

    python deploy/stripe_plans.py            # show what would be made or changed
    python deploy/stripe_plans.py --apply    # make it

The workbench finds each price by its lookup key (specdev-48k-month, specdev-128kplus-year...), so this can be
run again at any time: what is there already and right is left alone. Stripe never changes a price's amount, so
when PLANS changes a price this makes a new one and moves the lookup key to it (existing subscribers stay on
their old price until moved in Stripe's dashboard); the old price is archived.

It needs a key that may write products and prices, which the workbench's own restricted key may not: make a
restricted key with Products: Write and Prices: Write (test mode first), and give it when asked. It is used for
this run only and is not stored anywhere.
"""

from __future__ import annotations

import getpass
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from specdev import credits, subscriptions
from specdev.payments import PaymentError, Stripe

INTERVAL = {"monthly": "month", "annual": "year"}


def wanted() -> list[dict]:
    """Every price the plans need: lookup key, plan, billing, amount in pence."""
    return [{"key": subscriptions.lookup_key(plan, billing), "plan": plan, "billing": billing,
             "amount": round(spec[billing] * 100)}
            for plan, spec in credits.PLANS.items() if spec["cycles"] for billing in credits.BILLING]


def product_for(stripe: Stripe, plan: str, apply: bool) -> str | None:
    """The product of a plan (found by its metadata), made if need be; None when only looking."""
    spec = credits.PLANS[plan]
    found = stripe._send("GET", "/products/search", {"query": f"metadata['specdev_plan']:'{plan}' AND active:'true'"})
    if found.get("data"):
        return found["data"][0]["id"]
    print(f"  make product: {spec['label']} plan")
    if not apply:
        return None
    made = stripe._send("POST", "/products", {
        "name": f"{spec['label']} plan", "metadata": {"specdev_plan": plan},
        "description": f"{spec['cycles']:,} cycles a month for the workbench. Unused cycles carry over one month."})
    return made["id"]


def main(argv: list[str]) -> int:
    apply = "--apply" in argv
    key = os.environ.get("STRIPE_SETUP_KEY") or getpass.getpass("Stripe key with Products and Prices: Write: ").strip()
    if not key:
        print("No key given.")
        return 1
    stripe = Stripe(key)
    print(("TEST" if stripe.test_mode else "LIVE") + " mode" + ("" if apply else " (looking only: add --apply to make it)"))
    try:
        keys = [w["key"] for w in wanted()]
        prices = {p["lookup_key"]: p for p in stripe._send("GET", "/prices", {"lookup_keys": keys, "limit": 100}).get("data", [])}
        for w in wanted():
            have = prices.get(w["key"])
            if have and have.get("active") and have.get("unit_amount") == w["amount"] and have.get("currency") == credits.CURRENCY \
                    and (have.get("recurring") or {}).get("interval") == INTERVAL[w["billing"]]:
                print(f"  ok: {w['key']} {credits.SYMBOL}{w['amount'] / 100:g}")
                continue
            print(f"  {'replace' if have else 'make'} price: {w['key']} {credits.SYMBOL}{w['amount'] / 100:g} a {INTERVAL[w['billing']]}")
            product = product_for(stripe, w["plan"], apply)
            if not apply:
                continue
            stripe._send("POST", "/prices", {
                "product": product, "currency": credits.CURRENCY, "unit_amount": w["amount"],
                "recurring": {"interval": INTERVAL[w["billing"]]}, "lookup_key": w["key"], "transfer_lookup_key": True,
                "tax_behavior": "inclusive", "metadata": {"plan": w["plan"], "billing": w["billing"]},
                "nickname": f"{credits.PLANS[w['plan']]['label']} {w['billing']}"})
            if have:
                stripe._send("POST", f"/prices/{have['id']}", {"active": False})
    except PaymentError as exc:
        print(exc)
        return 1
    if apply:
        print("Done. Now set up the billing portal (deploy/PAYMENTS.md, Plans) so people can switch between these.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
