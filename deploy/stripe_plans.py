"""Set Stripe up for the plans (specdev/credits.py PLANS): prices, the billing portal and the webhook.

    python deploy/stripe_plans.py                       # show what would be made or changed
    python deploy/stripe_plans.py --apply               # make it
    SPECDEV_STACK=specdev-full python deploy/stripe_plans.py --apply    # the webhook of another site's stack

It does three things, each safe to run again (what is there already and right is left alone):

1. **Prices.** A product for each plan, with a monthly and a yearly price, found by lookup key
   (specdev-48k-month, specdev-128kplus-year...). Stripe never changes a price's amount, so when PLANS
   changes a price this makes a new one and moves the lookup key to it (existing subscribers stay on
   their old price until moved in Stripe's dashboard); the old price is archived.
2. **The billing portal** (where people change plan, card or cancel): a configuration tagged
   ``specdev: plans`` that lets them switch between the plans' prices (upgrades now, prorated;
   downgrades at the end of the period), cancel at the end of the period, update their card and see
   invoices. payments.Stripe.portal uses it.
3. **The webhook.** The endpoint at the stack's PaymentsWebhookUrl (deploy/specdev.yaml) gets every
   event the workbench takes (payments.EVENTS). If there is no endpoint for that address yet, it is
   made, and its signing secret goes straight into SSM (/specdev/stripe/webhook-secret, where the
   Lambda reads it) without being shown.

It needs a key that may write products, prices, the portal's configuration and webhook endpoints, which
the workbench's own restricted key may not: in test mode, the account's test secret key (sk_test_...)
will do; for live, a restricted key with Products, Prices, Customer portal and Webhook Endpoints: Write.
It is asked for, used for this run only and not stored anywhere.
"""

from __future__ import annotations

import getpass
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from specdev import credits, payments, subscriptions
from specdev.payments import PaymentError, Stripe

INTERVAL = {"monthly": "month", "annual": "year"}
STACK = os.environ.get("SPECDEV_STACK") or "specdev"
REGION = "us-east-1"
SECRET_PARAM = "/specdev/stripe/webhook-secret"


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


def prices(stripe: Stripe, apply: bool) -> dict[str, dict]:
    """1. Make or fix the plans' prices. The prices by lookup key, as they are after this."""
    print("Prices")
    keys = [w["key"] for w in wanted()]
    have_all = {p["lookup_key"]: p for p in stripe._send("GET", "/prices", {"lookup_keys": keys, "limit": 100,
                                                                             "expand": ["data.product"]}).get("data", [])}
    out = {}
    for w in wanted():
        have = have_all.get(w["key"])
        if have and have.get("active") and have.get("unit_amount") == w["amount"] and have.get("currency") == credits.CURRENCY \
                and (have.get("recurring") or {}).get("interval") == INTERVAL[w["billing"]]:
            print(f"  ok: {w['key']} {credits.SYMBOL}{w['amount'] / 100:g}")
            out[w["key"]] = have
            continue
        print(f"  {'replace' if have else 'make'} price: {w['key']} {credits.SYMBOL}{w['amount'] / 100:g} a {INTERVAL[w['billing']]}")
        product = product_for(stripe, w["plan"], apply)
        if not apply:
            continue
        out[w["key"]] = stripe._send("POST", "/prices", {
            "product": product, "currency": credits.CURRENCY, "unit_amount": w["amount"],
            "recurring": {"interval": INTERVAL[w["billing"]]}, "lookup_key": w["key"], "transfer_lookup_key": True,
            "tax_behavior": "inclusive", "metadata": {"plan": w["plan"], "billing": w["billing"]},
            "nickname": f"{credits.PLANS[w['plan']]['label']} {w['billing']}"})
        if have:
            stripe._send("POST", f"/prices/{have['id']}", {"active": False})
    return out


def portal(stripe: Stripe, made: dict[str, dict], apply: bool) -> None:
    """2. The billing portal's configuration for the plans (made, or brought up to date)."""
    print("Billing portal")
    if len(made) < len(wanted()):
        print("  (after the prices are made)")
        return
    by_product: dict[str, list[str]] = {}
    for price in made.values():
        product = price["product"]["id"] if isinstance(price["product"], dict) else price["product"]
        by_product.setdefault(product, []).append(price["id"])
    fields = {
        "business_profile": {"headline": "Your workbench plan"},
        "features": {
            "subscription_update": {
                "enabled": True, "default_allowed_updates": ["price"], "proration_behavior": "always_invoice",
                "products": [{"product": p, "prices": ids} for p, ids in sorted(by_product.items())],
                "schedule_at_period_end": {"conditions": [{"type": "decreasing_item_amount"},
                                                          {"type": "shortening_interval"}]}},
            "subscription_cancel": {"enabled": True, "mode": "at_period_end",
                                    "cancellation_reason": {"enabled": True, "options": [
                                        "too_expensive", "unused", "missing_features", "switched_service", "other"]}},
            "payment_method_update": {"enabled": True},
            "invoice_history": {"enabled": True},
            "customer_update": {"enabled": False},
        },
        "metadata": {"specdev": "plans"},
    }
    found = payments.portal_configuration(stripe)
    print(f"  {'update' if found else 'make'} the plans' portal configuration" + (f" {found}" if found else ""))
    if apply:
        stripe._send("POST", "/billing_portal/configurations" + (f"/{found}" if found else ""), fields)


def stack_webhook_url() -> str:
    run = subprocess.run(["aws", "cloudformation", "describe-stacks", "--region", REGION, "--stack-name", STACK,
                          "--query", "Stacks[0].Outputs[?OutputKey=='PaymentsWebhookUrl'].OutputValue",
                          "--output", "text", "--no-cli-pager"], capture_output=True, text=True)
    url = run.stdout.strip()
    if run.returncode or not url.startswith("https://"):
        raise SystemExit(f"Stack {STACK} has no PaymentsWebhookUrl output: {run.stderr.strip() or url}")
    return url


def store_secret(secret: str) -> None:
    """Put the webhook's signing secret into SSM, through a file (not the command line) that is then removed."""
    fd, name = tempfile.mkstemp(suffix=".json")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump({"Name": SECRET_PARAM, "Type": "SecureString", "Value": secret, "Overwrite": True}, f)
        run = subprocess.run(["aws", "ssm", "put-parameter", "--region", REGION, "--cli-input-json", f"file://{name}",
                              "--no-cli-pager"], capture_output=True, text=True)
        if run.returncode:
            raise SystemExit(f"Could not store the webhook secret in SSM: {run.stderr.strip()}")
    finally:
        os.unlink(name)


def webhook(stripe: Stripe, apply: bool) -> None:
    """3. The webhook endpoint for the stack's Lambda, with every event the workbench takes."""
    url = stack_webhook_url()
    print(f"Webhook ({STACK}: {url})")
    events = sorted(payments.EVENTS)
    endpoints = stripe._send("GET", "/webhook_endpoints", {"limit": 100}).get("data", [])
    found = next((e for e in endpoints if e.get("url") == url), None)
    if found:
        missing = sorted(set(events) - set(found.get("enabled_events") or []))
        if not missing and found.get("status") == "enabled":
            print(f"  ok: {found['id']} takes all {len(events)} events")
            return
        print(f"  update {found['id']}: add {', '.join(missing) or '(none)'}" + ("" if found.get("status") == "enabled" else ", enable it"))
        if apply:
            stripe._send("POST", f"/webhook_endpoints/{found['id']}",
                         {"enabled_events": sorted(set(events) | set(found.get("enabled_events") or [])), "disabled": False})
        return
    print(f"  make an endpoint for {len(events)} events, and put its signing secret in SSM {SECRET_PARAM}")
    if apply:
        made = stripe._send("POST", "/webhook_endpoints", {"url": url, "enabled_events": events,
                                                            "description": f"specdev {STACK}: packs and plans"})
        store_secret(made["secret"])
        print(f"  made {made['id']}; the secret is in SSM")


def main(argv: list[str]) -> int:
    apply = "--apply" in argv
    key = os.environ.get("STRIPE_SETUP_KEY") or getpass.getpass("Stripe key (test: sk_test_...): ").strip()
    if not key:
        print("No key given.")
        return 1
    stripe = Stripe(key)
    print(("TEST" if stripe.test_mode else "LIVE") + " mode" + ("" if apply else " (looking only: add --apply to make it)"))
    try:
        made = prices(stripe, apply)
        portal(stripe, made, apply)
        webhook(stripe, apply)
    except PaymentError as exc:
        print(exc)
        return 1
    if apply:
        print("Done.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
