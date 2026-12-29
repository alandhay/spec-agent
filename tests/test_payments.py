"""Buying cycles through Stripe: Checkout, confirming on return, the webhook inbox, refunds and disputes.

No network: Stripe is a fake (payments.Stripe's ``send``), S3 and the Lambda's boto3 are fakes too.
"""

from __future__ import annotations

import hashlib
import hmac
import io
import json
import sys
import time
import types
from pathlib import Path

import pytest

from specdev import credits, payments, settings, workspaces

PERSON = "0f8fad5b-d9cb-469f-a165-70867728950e"
OTHER = "7c9e6679-7425-40de-944b-e07fc1f90ae7"
SECRET = "whsec_test_secret"


def sign(payload: bytes, secret: str = SECRET, at: int | None = None) -> str:
    at = int(time.time()) if at is None else at
    return f"t={at},v1=" + hmac.new(secret.encode(), f"{at}.".encode() + payload, hashlib.sha256).hexdigest()


def session(sid="cs_test_a1b2c3d4e5", person=PERSON, pack="C30", status="paid", **more) -> dict:
    price = round(credits.PACKS[pack]["price"] * 100)
    return {"object": "checkout.session", "id": sid, "payment_status": status, "client_reference_id": person,
            "metadata": {"person": person, "pack": pack}, "currency": "gbp", "amount_subtotal": price,
            "amount_total": price, "payment_intent": "pi_" + sid[-10:], "livemode": False, **more}


class FakeStripe:
    """Answers the calls payments.Stripe makes, and remembers them."""

    def __init__(self):
        self.calls, self.sessions, self.intents = [], {}, {}

    def __call__(self, method, path, fields):
        self.calls.append((method, path, fields))
        if method == "POST" and path == "/checkout/sessions":
            return {"id": "cs_test_new", "url": "https://checkout.stripe.com/c/pay/cs_test_new"}
        if path.startswith("/checkout/sessions/"):
            return self.sessions[path.rsplit("/", 1)[1]]
        if path.startswith("/payment_intents/"):
            return self.intents[path.rsplit("/", 1)[1]]
        raise AssertionError(path)


@pytest.fixture
def stripe(monkeypatch, tmp_path):
    fake = FakeStripe()
    monkeypatch.setattr(settings, "DATA", tmp_path)
    monkeypatch.setattr(settings, "STRIPE_TERMS", False)
    monkeypatch.setattr(credits, "WEEKLY", 0)
    monkeypatch.setattr(payments, "_stripe", payments.Stripe("rk_test_x", send=fake))
    yield fake
    payments.forget_key()


def person_ws(home: Path, email="alice@example.com"):
    ws = workspaces.Workspace.__new__(workspaces.Workspace)
    ws.hosted, ws.email, ws.home, ws._free_day = True, email, home, None
    ws.wallet = workspaces.wallet(home)
    return ws


# -- the parts -------------------------------------------------------------------------------------

def test_form_flattens_nested_fields_the_way_stripe_reads_them():
    assert payments.form({"a": 1, "b": {"c": [{"d": "x"}, 2]}, "e": True, "f": None}) == [
        ("a", "1"), ("b[c][0][d]", "x"), ("b[c][1]", "2"), ("e", "true")]


def test_verify_accepts_only_a_recent_signature_with_the_secret():
    body = json.dumps({"id": "evt_1", "type": "checkout.session.completed"}).encode()
    assert payments.verify(body, sign(body), SECRET)["id"] == "evt_1"
    for header in (sign(body, "whsec_other"), sign(body, at=int(time.time()) - 600), "", "t=x,v1=00"):
        with pytest.raises(payments.PaymentError):
            payments.verify(body, header, SECRET)
    with pytest.raises(payments.PaymentError):
        payments.verify(body + b" ", sign(body), SECRET)          # changed after signing


def test_paid_pack_needs_a_paid_session_for_a_pack_at_its_price():
    assert payments.paid_pack(session()) == (PERSON, "C30")
    assert payments.paid_pack(session(status="unpaid")) is None
    assert payments.paid_pack(session(pack="C30", amount_subtotal=100, amount_total=100)) is None
    assert payments.paid_pack(session(currency="usd")) is None
    assert payments.paid_pack({**session(), "metadata": {"person": PERSON, "pack": "C999"}}) is None
    assert payments.paid_pack({"object": "charge", "id": "ch_1"}) is None


def test_a_buyer_paying_in_their_own_currency_still_gets_the_pack():
    # Adaptive Pricing (on by default): a buyer in France paid €6.20 for the £5 C15 (sandbox, 2026-12-16).
    # The session stays in pounds; what they paid in euros is only in presentment_details.
    paid_in_euros = session(pack="C15", presentment_details={"presentment_amount": 620, "presentment_currency": "eur"})
    assert payments.paid_pack(paid_in_euros) == (PERSON, "C15")


def test_checkout_asks_for_the_pack_in_pounds_tagged_with_the_person(stripe):
    made = payments.stripe().checkout(PERSON, "alice@example.com", "C60", "https://numbertoobig.com")
    assert made["url"].startswith("https://checkout.stripe.com/")
    method, path, fields = stripe.calls[-1]
    item = fields["line_items"][0]["price_data"]
    assert (method, path) == ("POST", "/checkout/sessions") and fields["mode"] == "payment"
    assert item["currency"] == "gbp" and item["unit_amount"] == 2000 and "2,100 cycles" in item["product_data"]["name"]
    assert fields["client_reference_id"] == PERSON
    assert fields["metadata"] == fields["payment_intent_data"]["metadata"] == {"person": PERSON, "pack": "C60"}
    assert fields["payment_intent_data"]["statement_descriptor_suffix"] == "C60 CYCLES"
    assert fields["success_url"] == "https://numbertoobig.com/?paid={CHECKOUT_SESSION_ID}"
    assert "14-day right to cancel" in fields["custom_text"]["submit"]["message"]
    assert fields["customer_email"] == "alice@example.com" and "consent_collection" not in fields


# -- the wallet ------------------------------------------------------------------------------------

def test_a_payment_adds_its_pack_once(tmp_path):
    w = credits.Wallet(tmp_path, carried_usd=0)
    assert w.buy("C30", payment="cs_test_1", payment_intent="pi_1")["cycles"] == 1000
    assert w.buy("C30", payment="cs_test_1") is None
    assert w.balance() == 1000 and w.bought_with("pi_1")["payment"] == "cs_test_1"


def test_revoke_takes_back_only_what_is_unspent_and_never_twice(tmp_path):
    w = credits.Wallet(tmp_path, carried_usd=0)
    grant = w.buy("C30", payment="cs_test_1", payment_intent="pi_1")
    w.hold("r1")
    w.settle("r1", 300, {"request": "a game"})                     # 700 left
    assert w.revoke(grant["id"], 0.5, "refunded")["cycles"] == 500  # half the pack
    assert w.revoke(grant["id"], 0.5, "refunded") is None           # the same refund again
    assert w.revoke(grant["id"], 1.0, "refunded")["cycles"] == 200  # the rest, less what was spent
    assert w.balance() == 0 and w.revoke(grant["id"], 1.0, "disputed") is None


# -- confirming on return, and the webhook's events ------------------------------------------------

def test_coming_back_from_stripe_adds_the_cycles_once(stripe, tmp_path):
    ws = person_ws(tmp_path / PERSON)
    stripe.sessions["cs_test_a1b2c3d4e5"] = session()
    assert ws.confirm_payment("cs_test_a1b2c3d4e5") == 1000
    assert ws.confirm_payment("cs_test_a1b2c3d4e5") == 0           # a reload of the page
    assert workspaces.apply_payment_event({"type": "checkout.session.completed",
                                           "data": {"object": session()}}) is None   # the webhook, later
    assert ws.wallet.balance() == 300 + 1000                         # welcome + the pack
    log = [json.loads(line) for line in (tmp_path / PERSON / "log.jsonl").read_text().splitlines()]
    assert [(e["pack"], e["payment"], e["currency"]) for e in log] == [("C30", "cs_test_a1b2c3d4e5", "gbp")]


def test_confirm_refuses_someone_elses_or_an_unpaid_session(stripe, tmp_path):
    ws = person_ws(tmp_path / PERSON)
    stripe.sessions["cs_test_theirs123"] = session("cs_test_theirs123", person=OTHER)
    stripe.sessions["cs_test_unpaid123"] = session("cs_test_unpaid123", status="unpaid")
    for sid in ("cs_test_theirs123", "cs_test_unpaid123", "not-a-session", ""):
        with pytest.raises(workspaces.Refused):
            ws.confirm_payment(sid)
    assert ws.wallet.balance() == 300


def test_the_webhook_adds_the_cycles_when_the_tab_was_closed(stripe, tmp_path):
    event = {"id": "evt_1", "type": "checkout.session.completed", "data": {"object": session()}}
    assert workspaces.buyer_of(event) == PERSON
    assert workspaces.apply_payment_event(event)["cycles"] == 1000
    assert workspaces.apply_payment_event(event) is None             # Stripe sends it again
    assert credits.Wallet(tmp_path / PERSON).balance() == 1300


def test_a_refund_or_dispute_takes_the_pack_back(stripe, tmp_path):
    workspaces.apply_payment_event({"type": "checkout.session.completed", "data": {"object": session()}})
    intent = session()["payment_intent"]
    stripe.intents[intent] = {"id": intent, "metadata": {"person": PERSON, "pack": "C30"}}
    refund = {"id": "evt_2", "type": "charge.refunded",
              "data": {"object": {"object": "charge", "payment_intent": intent, "amount": 1000, "amount_refunded": 250,
                                  "metadata": {"person": PERSON}}}}
    assert workspaces.apply_payment_event(refund)["cycles"] == 250
    dispute = {"id": "evt_3", "type": "charge.dispute.created",          # no metadata: Stripe is asked
               "data": {"object": {"object": "dispute", "payment_intent": intent}}}
    assert workspaces.apply_payment_event(dispute)["cycles"] == 750
    w = credits.Wallet(tmp_path / PERSON)
    assert w.balance() == 300 and [e["why"] for e in w.entries() if e["kind"] == "revoke"] == ["refunded", "disputed"]


def test_packs_go_to_stripe_when_it_is_set_up(stripe, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "ADMINS", set())
    monkeypatch.setattr(settings, "FREE_PACKS", False)
    ws = person_ws(tmp_path / PERSON)
    assert ws.can_buy
    assert ws.top_up("C15", "https://numbertoobig.com").startswith("https://checkout.stripe.com/")
    assert ws.wallet.balance() == 300                                 # nothing until it is paid


# -- where Stripe sends people back to ----------------------------------------------------------

def test_back_to_is_one_of_the_sites_own_names(monkeypatch):
    from specdev import server

    monkeypatch.setattr(settings, "PUBLIC_URL", "https://d123.cloudfront.net")
    monkeypatch.setattr(settings, "HOSTS", {"numbertoobig.com", "www.numbertoobig.com"})
    monkeypatch.setattr(settings, "POOL", "us-east-1_x")
    assert server.back_to("https://numbertoobig.com") == "https://numbertoobig.com"
    assert server.back_to("https://d123.cloudfront.net") == "https://d123.cloudfront.net"
    for origin in ("https://evil.example", "http://numbertoobig.com", "https://numbertoobig.com/x", "", "null"):
        assert server.back_to(origin) == "https://d123.cloudfront.net"


# -- the inbox the Lambda fills --------------------------------------------------------------------

class FakeS3:
    def __init__(self, objects):
        self.objects = dict(objects)

    def list_objects_v2(self, Bucket, Prefix, MaxKeys):
        return {"Contents": [{"Key": k} for k in sorted(self.objects) if k.startswith(Prefix)]}

    def get_object(self, Bucket, Key):
        return {"Body": io.BytesIO(self.objects[Key])}

    def copy_object(self, Bucket, Key, CopySource):
        self.objects[Key] = self.objects[CopySource["Key"]]

    def delete_object(self, Bucket, Key):
        del self.objects[Key]

    def put_object(self, Bucket, Key, Body, ContentType=None):
        self.objects[Key] = Body


def test_the_inbox_moves_applied_events_and_keeps_failed_ones():
    s3 = FakeS3({"payments/inbox/evt_1.json": b'{"id": "evt_1"}', "payments/inbox/evt_2.json": b'{"id": "evt_2"}'})

    def apply(event):
        if event["id"] == "evt_2":
            raise payments.PaymentError("Stripe is down")

    assert payments.Inbox("bucket", s3).take(apply) == 1
    assert sorted(s3.objects) == ["payments/done/evt_1.json", "payments/inbox/evt_2.json"]
    assert payments.Inbox("", s3).take(apply) == 0                     # no bucket: nothing to do


def hook_module(s3, started):
    """The webhook Lambda's code, out of deploy/specdev.yaml, run with fake AWS clients."""
    text = (Path(__file__).resolve().parents[1] / "deploy" / "specdev.yaml").read_text(encoding="utf-8")
    start = text.index("ZipFile: |", text.index("  PaymentsHook:"))
    lines = []
    for line in text[start:].splitlines()[1:]:
        if line.strip() and not line.startswith(" " * 10):
            break
        lines.append(line[10:])

    class EC2:
        def describe_instances(self, InstanceIds):
            return {"Reservations": [{"Instances": [{"State": {"Name": "stopped"}}]}]}

        def start_instances(self, InstanceIds):
            started.append(InstanceIds)

    class SSM:
        def get_parameter(self, Name, WithDecryption):
            return {"Parameter": {"Value": SECRET}}

    clients = {"s3": s3, "ec2": EC2(), "ssm": SSM()}
    fake_boto3 = types.SimpleNamespace(client=lambda name: clients[name])
    module = types.ModuleType("hook")
    saved = sys.modules.get("boto3")
    sys.modules["boto3"] = fake_boto3
    try:
        exec(compile("\n".join(lines), "hook", "exec"), module.__dict__)
    finally:
        if saved is None:
            sys.modules.pop("boto3", None)
        else:
            sys.modules["boto3"] = saved
    return module


def test_the_webhook_lambda_keeps_signed_events_and_wakes_the_instance(monkeypatch):
    monkeypatch.setenv("INSTANCE", "i-123")
    monkeypatch.setenv("BUCKET", "bucket")
    monkeypatch.setenv("SECRET", "/specdev/stripe/webhook-secret")
    s3, started = FakeS3({}), []
    hook = hook_module(s3, started)
    body = json.dumps({"id": "evt_9", "type": "checkout.session.completed", "data": {"object": session()}}).encode()

    def call(payload, header):
        return hook.handler({"requestContext": {"http": {"method": "POST"}}, "body": payload.decode(),
                             "isBase64Encoded": False, "headers": {"Stripe-Signature": header}}, None)

    assert call(body, sign(body, "whsec_wrong"))["statusCode"] == 400 and not s3.objects
    assert call(body, sign(body))["statusCode"] == 200
    assert json.loads(s3.objects["payments/inbox/evt_9.json"])["id"] == "evt_9" and started == [["i-123"]]
    other = json.dumps({"id": "evt_10", "type": "customer.created"}).encode()
    assert call(other, sign(other))["body"] == "ignored" and "payments/inbox/evt_10.json" not in s3.objects


def test_the_key_is_read_from_ssm_in_the_region_the_deploy_sets(monkeypatch):
    asked = {}

    def client(name, region_name=None):
        asked.update(name=name, region=region_name)
        return types.SimpleNamespace(get_parameter=lambda Name, WithDecryption: {"Parameter": {"Value": "rk_test_y\n"}})

    monkeypatch.setitem(sys.modules, "boto3", types.SimpleNamespace(client=client))
    monkeypatch.setenv("AWS_REGION", "us-east-1")               # and no AWS_DEFAULT_REGION, as in /etc/specdev.env
    monkeypatch.setattr(settings, "STRIPE_KEY", "")
    monkeypatch.setattr(settings, "STRIPE_KEY_PARAM", "/specdev/stripe/secret-key")
    payments.forget_key()
    try:
        assert payments.stripe().key == "rk_test_y" and asked == {"name": "ssm", "region": "us-east-1"}
    finally:
        payments.forget_key()
