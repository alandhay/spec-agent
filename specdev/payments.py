"""Buying cycles: cassette packs (credits.PACKS) paid for through Stripe Checkout.

How a purchase goes:

1. A pack button on the page posts /api/topup. The server makes a Checkout Session for that pack,
   in pounds, tagged with the person's id (client_reference_id and metadata, on the session and on its
   payment), and the page goes to Stripe's own payment page. Card details never reach this server.
2. Stripe sends the person back to /?paid=<session id>. The page asks the server to confirm it
   (/api/topup/confirm): the server fetches the session from Stripe (never trusting the address) and,
   if it is paid and theirs, adds the pack's cycles.
3. Stripe also sends a signed webhook (checkout.session.completed), for when the tab was closed.
   It goes to a Lambda (deploy/specdev.yaml, PaymentsHook) because this server is often asleep: the
   Lambda checks the signature, leaves the event in the bucket under payments/inbox/ and starts the
   instance; the janitor here takes events from the inbox every minute (``Inbox``).

Either way a session's cycles are added once: the grant records the session id (Wallet.buy).
Refunds and disputes (charge.refunded, charge.dispute.created) take back the pack's cycles that are
not spent yet, in proportion to what was refunded (Wallet.revoke).

Settings (settings.py): SPECDEV_STRIPE_KEY_PARAM names the SSM parameter holding the restricted key
(hosted; read with the instance's role, so the key is never in a file), or SPECDEV_STRIPE_KEY gives it
directly (trying it on your own machine). Without either, packs cannot be bought: admins (and
everyone with SPECDEV_FREE_PACKS=1) are given them free, as before.

Standard library only, apart from boto3 for SSM and S3 when hosted.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from . import credits, settings, subscriptions

API = "https://api.stripe.com/v1"
TOLERANCE_S = 300                       # how old a webhook's signature may be
INBOX = "payments/inbox/"               # events the webhook Lambda left in the bucket
DONE = "payments/done/"                 # and where they go once applied
EVENTS = ("checkout.session.completed", "checkout.session.async_payment_succeeded",
          "charge.refunded", "charge.dispute.created") + subscriptions.SUBSCRIPTION_EVENTS + subscriptions.INVOICE_EVENTS
PLAN_WAIVER = ("Your plan starts, and this month's cycles are added, as soon as you pay. By paying you ask for that "
               "straight away and accept that you lose the 14-day right to cancel for this period. You can cancel "
               "at any time from your wallet; the plan then ends when the period you paid for does.")
# Shown on Stripe's page above the Pay button. The UK's Consumer Contracts Regulations give 14 days to
# cancel digital content unless the buyer asks for it straight away and accepts losing that right.
WAIVER = ("Your cycles are added to your account as soon as you pay. By paying you ask for them straight away "
          "and accept that you lose the 14-day right to cancel once they are added.")


class PaymentError(Exception):
    """Talking to Stripe went wrong, or what came back cannot be trusted; worded for the person or a log."""


def form(fields: dict, prefix: str = "") -> list[tuple[str, str]]:
    """Nested dicts and lists as Stripe's form fields: {"a": {"b": [1]}} -> [("a[b][0]", "1")]."""
    out: list[tuple[str, str]] = []
    for key, value in fields.items():
        name = f"{prefix}[{key}]" if prefix else str(key)
        if isinstance(value, dict):
            out += form(value, name)
        elif isinstance(value, (list, tuple)):
            out += form({str(i): v for i, v in enumerate(value)}, name)
        elif isinstance(value, bool):
            out.append((name, "true" if value else "false"))
        elif value is not None:
            out.append((name, str(value)))
    return out


class Stripe:
    """The few calls the workbench makes to Stripe's API, over HTTPS with the restricted key."""

    def __init__(self, key: str, *, send=None) -> None:
        self.key = key
        self._send = send or self._http           # (method, path, fields) -> parsed JSON; replaced in tests

    @property
    def test_mode(self) -> bool:
        return self.key.startswith(("sk_test_", "rk_test_"))

    def _http(self, method: str, path: str, fields: dict) -> dict:
        data = urllib.parse.urlencode(form(fields)).encode()
        url = f"{API}{path}" + (f"?{data.decode()}" if method == "GET" and data else "")
        request = urllib.request.Request(url, data=data if method == "POST" else None, method=method,
                                         headers={"Authorization": f"Bearer {self.key}"})
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                return json.loads(response.read())
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")
            try:
                detail = json.loads(detail)["error"]["message"]
            except (ValueError, KeyError, TypeError):
                pass
            raise PaymentError(f"Stripe refused ({exc.code}): {detail}") from None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise PaymentError(f"Could not reach Stripe: {exc}") from None

    def checkout(self, person: str, email: str, pack: str, back: str) -> dict:
        """A Checkout Session for one pack, bought by ``person``; ``back`` is the page to return to."""
        spec = credits.PACKS[pack]
        tags = {"person": person, "pack": pack}
        fields = {
            "mode": "payment",
            "line_items": [{"quantity": 1, "price_data": {
                "currency": credits.CURRENCY, "unit_amount": round(spec["price"] * 100),
                "product_data": {"name": f"{spec['label']} cassette: {spec['cycles']:,} cycles",
                                 "description": f"Cycles for the workbench, {spec['note']}. Bought cycles never expire."}}}],
            "client_reference_id": person,
            "metadata": tags,
            "payment_intent_data": {"metadata": tags,
                                    "statement_descriptor_suffix": f"{spec['label']} CYCLES"},
            "custom_text": {"submit": {"message": WAIVER}},
            "success_url": f"{back}/?paid={{CHECKOUT_SESSION_ID}}",
            "cancel_url": f"{back}/?unpaid=1",
        }
        if settings.STRIPE_TERMS:            # needs the terms page's address set in Stripe's settings
            fields["consent_collection"] = {"terms_of_service": "required"}
            fields["custom_text"]["terms_of_service_acceptance"] = {"message": WAIVER}
        if email:
            fields["customer_email"] = email
        session = self._send("POST", "/checkout/sessions", fields)
        if not session.get("url"):
            raise PaymentError("Stripe made no payment page.")
        return session

    def price(self, plan: str, billing: str) -> dict:
        """A plan's price, found by its lookup key (made in Stripe by deploy/stripe_plans.py)."""
        key = subscriptions.lookup_key(plan, billing)
        found = self._send("GET", "/prices", {"lookup_keys": [key], "active": True, "limit": 1}).get("data") or []
        if not found:
            raise PaymentError(f"Stripe has no price {key}: run deploy/stripe_plans.py.")
        price = found[0]
        expected = round(credits.PLANS[plan][billing] * 100)
        if price.get("currency") != credits.CURRENCY or int(price.get("unit_amount") or 0) != expected:
            raise PaymentError(f"Stripe's price {key} is not {credits.SYMBOL}{credits.PLANS[plan][billing]}: "
                               f"run deploy/stripe_plans.py.")
        return price

    def subscribe(self, person: str, email: str, customer: str, plan: str, billing: str, back: str) -> dict:
        """A Checkout Session for a subscription to ``plan``, billed ``billing``; ``customer`` is the person's
        Stripe customer if they have had a subscription before (so their card and history are kept together)."""
        spec, price = credits.PLANS[plan], self.price(plan, billing)
        tags = {"person": person, "plan": plan, "billing": billing}
        fields = {
            "mode": "subscription",
            "line_items": [{"price": price["id"], "quantity": 1}],
            "client_reference_id": person,
            "metadata": tags,
            "subscription_data": {"metadata": tags,
                                  "description": f"{spec['label']} plan: {spec['cycles']:,} cycles a month"},
            "custom_text": {"submit": {"message": PLAN_WAIVER}},
            "success_url": f"{back}/?subscribed={{CHECKOUT_SESSION_ID}}",
            "cancel_url": f"{back}/?unpaid=1",
        }
        if settings.STRIPE_TERMS:
            fields["consent_collection"] = {"terms_of_service": "required"}
            fields["custom_text"]["terms_of_service_acceptance"] = {"message": PLAN_WAIVER}
        if customer:
            fields["customer"] = customer
        elif email:
            fields["customer_email"] = email
        session = self._send("POST", "/checkout/sessions", fields)
        if not session.get("url"):
            raise PaymentError("Stripe made no payment page.")
        return session

    def portal(self, customer: str, back: str) -> str:
        """The address of Stripe's billing portal for a customer: change plan, card, cancel, invoices. It uses
        the configuration deploy/stripe_plans.py made for the plans (else the account's default)."""
        fields = {"customer": customer, "return_url": f"{back}/?plan=1"}
        configuration = portal_configuration(self)
        if configuration:
            fields["configuration"] = configuration
        found = self._send("POST", "/billing_portal/sessions", fields)
        if not found.get("url"):
            raise PaymentError("Stripe made no billing page.")
        return found["url"]

    def session(self, session_id: str, *expand: str) -> dict:
        return self._send("GET", f"/checkout/sessions/{urllib.parse.quote(session_id)}",
                          {"expand": list(expand)} if expand else {})

    def payment(self, intent_id: str) -> dict:
        return self._send("GET", f"/payment_intents/{urllib.parse.quote(intent_id)}", {})


_portal_configuration: dict[str, str] = {}      # key -> configuration id, found once


def portal_configuration(client: Stripe) -> str:
    """The id of the billing portal's configuration for the plans (tagged ``specdev: plans``); "" if none."""
    if client.key not in _portal_configuration or not _portal_configuration[client.key]:
        found = client._send("GET", "/billing_portal/configurations", {"active": True, "limit": 100}).get("data") or []
        _portal_configuration[client.key] = next(
            (c["id"] for c in found if (c.get("metadata") or {}).get("specdev") == "plans"), "")
    return _portal_configuration[client.key]


def verify(payload: bytes, header: str, secret: str, now: float | None = None) -> dict:
    """The webhook's event, if Stripe signed it with ``secret`` recently; else PaymentError.

    (The Lambda in deploy/specdev.yaml does the same check before an event reaches the inbox.)
    """
    parts: dict[str, list[str]] = {}
    for item in (header or "").split(","):
        key, _, value = item.strip().partition("=")
        parts.setdefault(key, []).append(value)
    try:
        stamp = int(parts["t"][0])
    except (KeyError, ValueError):
        raise PaymentError("The webhook has no usable signature.") from None
    expected = hmac.new(secret.encode(), f"{stamp}.".encode() + payload, hashlib.sha256).hexdigest()
    if not any(hmac.compare_digest(expected, sig) for sig in parts.get("v1", [])):
        raise PaymentError("The webhook's signature does not match.")
    if abs((now or time.time()) - stamp) > TOLERANCE_S:
        raise PaymentError("The webhook's signature is too old.")
    try:
        return json.loads(payload)
    except ValueError:
        raise PaymentError("The webhook is not JSON.") from None


def paid_pack(session: dict) -> tuple[str, str] | None:
    """(person, pack) for a Checkout Session that is paid for one of our packs; None for anything else."""
    if session.get("object") != "checkout.session" or session.get("payment_status") != "paid":
        return None
    tags = session.get("metadata") or {}
    person, pack = tags.get("person") or session.get("client_reference_id"), tags.get("pack")
    if not person or pack not in credits.PACKS or not session.get("id"):
        return None
    if session.get("currency") and session["currency"] != credits.CURRENCY:
        return None
    # Paid at least the pack's price (Stripe Tax may add VAT on top; a discount would make it less).
    if int(session.get("amount_subtotal") or session.get("amount_total") or 0) < round(credits.PACKS[pack]["price"] * 100):
        return None
    return person, pack


# -- the key ------------------------------------------------------------------------------------

_stripe: Stripe | None = None
_stripe_lock = threading.Lock()


def stripe() -> Stripe | None:
    """The Stripe client, or None when no key is set (packs are then not on sale)."""
    global _stripe
    with _stripe_lock:
        if _stripe is None:
            key = settings.STRIPE_KEY
            if not key and settings.STRIPE_KEY_PARAM:
                try:
                    import boto3

                    # boto3 does not read AWS_REGION, which is the one the deploy sets (for Claude Code)
                    ssm = boto3.client("ssm", region_name=os.environ.get("AWS_REGION") or None)
                    key = ssm.get_parameter(Name=settings.STRIPE_KEY_PARAM, WithDecryption=True)["Parameter"]["Value"]
                except Exception as exc:  # no parameter yet, no permission: not on sale, and say why once
                    print(f"payments: no Stripe key from {settings.STRIPE_KEY_PARAM}: {exc}", flush=True)
                    key = ""
            _stripe = Stripe(key.strip()) if key.strip() else Stripe("")
        return _stripe if _stripe.key else None


def enabled() -> bool:
    return stripe() is not None


def forget_key() -> None:
    """Read the key again next time (tests; a key changed in SSM is picked up on restart anyway)."""
    global _stripe
    with _stripe_lock:
        _stripe = None
        _portal_configuration.clear()


# -- the inbox the webhook Lambda fills ----------------------------------------------------------

class Inbox:
    """Events the webhook Lambda left in the bucket, taken one at a time and moved to done/ once applied."""

    def __init__(self, bucket: str, client=None) -> None:
        self.bucket, self._s3 = bucket, client

    def _client(self):
        if self._s3 is None:
            import boto3

            self._s3 = boto3.client("s3")
        return self._s3

    def take(self, apply) -> int:
        """Call ``apply(event)`` for each waiting event; an event whose apply raised stays for next time."""
        if not self.bucket:
            return 0
        s3, done = self._client(), 0
        listing = s3.list_objects_v2(Bucket=self.bucket, Prefix=INBOX, MaxKeys=100)
        for item in listing.get("Contents", []):
            key = item["Key"]
            try:
                event = json.loads(s3.get_object(Bucket=self.bucket, Key=key)["Body"].read())
                apply(event)
            except Exception as exc:
                print(f"payments: {key} not applied yet: {exc}", flush=True)
                continue
            s3.copy_object(Bucket=self.bucket, Key=DONE + key[len(INBOX):],
                           CopySource={"Bucket": self.bucket, "Key": key})
            s3.delete_object(Bucket=self.bucket, Key=key)
            done += 1
        return done
