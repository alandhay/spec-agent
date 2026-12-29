"""Plans: the monthly allowance, plan.json and what Stripe's subscription and invoice events do to it.

No network: Stripe is a fake (payments.Stripe's ``send``).
"""

from __future__ import annotations

import calendar
import time
import json

import pytest

from specdev import admin, credits, payments, settings, subscriptions, workspaces

PERSON = "0f8fad5b-d9cb-469f-a165-70867728950e"
T0 = calendar.timegm((2027, 1, 31, 12, 0, 0))          # a month end, to test short months


class Clock:
    def __init__(self, t: float = T0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


def sub_state(plan="48K", anchor=T0, months=1, status="active", **more) -> dict:
    return {"plan": plan, "billing": "monthly", "status": status, "id": "sub_1", "anchor": anchor,
            "paid_until": credits.add_months(anchor, months), "source": "stripe", **more}


# -- months and plans --------------------------------------------------------------------------

def test_months_keep_the_day_or_take_the_last_of_a_shorter_month():
    assert credits.add_months(T0, 1) == calendar.timegm((2027, 2, 28, 12, 0, 0))
    assert credits.add_months(T0, 2) == calendar.timegm((2027, 3, 31, 12, 0, 0))
    assert credits.add_months(T0, 13) == calendar.timegm((2028, 2, 29, 12, 0, 0))
    assert credits.month_of(T0, T0) == 0
    assert credits.month_of(T0, credits.add_months(T0, 1) - 1) == 0
    assert credits.month_of(T0, credits.add_months(T0, 1)) == 1
    assert credits.month_of(T0, credits.add_months(T0, 14) + 5) == 14


def test_the_plans_are_named_and_priced_as_proposed():
    assert list(credits.PLANS) == ["ZX81", "16K", "48K", "128K", "128K+"]
    for key, spec in credits.PLANS.items():
        assert spec["annual"] == 10 * spec["monthly"]                   # two months free
        if spec["cycles"]:
            # more cycles for the money than the C30 cassette (1,000 for £10), and more on bigger plans
            assert spec["cycles"] / spec["monthly"] > credits.PACKS["C30"]["cycles"] / credits.PACKS["C30"]["price"]
    paid = [s for s in credits.PLANS.values() if s["cycles"]]
    per_pound = [s["cycles"] / s["monthly"] for s in paid]
    assert per_pound == sorted(per_pound)


def test_every_plan_keeps_the_floor_markup_when_all_of_it_is_spent():
    card = credits.card()
    for spec in credits.PLANS.values():
        if spec["cycles"]:
            cost_gbp = spec["cycles"] * card.cycle_usd / card.markup / credits.USD_PER_GBP
            ex_vat = spec["monthly"] / 1.2
            assert ex_vat / cost_gbp >= card.floor, spec["label"]


def test_plan_of_is_the_free_plan_unless_paid_up_and_in_good_standing():
    assert credits.plan_of(None)["id"] == "ZX81"
    assert credits.plan_of({})["id"] == "ZX81"
    assert credits.plan_of(sub_state(), T0)["id"] == "48K"
    assert credits.plan_of(sub_state(status="past_due"), T0)["id"] == "ZX81"
    assert credits.plan_of(sub_state(status="canceled"), T0)["id"] == "ZX81"
    end = credits.add_months(T0, 1)
    assert credits.plan_of(sub_state(), end + credits.GRACE_S - 1)["id"] == "48K"      # a renewal on its way
    assert credits.plan_of(sub_state(), end + credits.GRACE_S + 1)["id"] == "ZX81"
    assert credits.plan_of(sub_state(plan="nonsense"), T0)["id"] == "ZX81"


# -- the allowance ---------------------------------------------------------------------------------

@pytest.fixture
def no_weekly(monkeypatch):
    monkeypatch.setattr(credits, "WEEKLY", 0)


def test_a_months_allowance_is_given_once_and_lasts_a_month_more(tmp_path, no_weekly):
    clock = Clock(T0 + 60)
    w = credits.Wallet(tmp_path, carried_usd=0, now=clock)
    state = sub_state(months=2)
    first = w.allowance(state)
    assert first["cycles"] == 1500 and first["source"] == "plan" and first["plan"] == "48K"
    assert first["expires"] == credits.add_months(T0, 2)
    assert w.allowance(state) is None
    clock.t = credits.add_months(T0, 1) + 60                # the second month
    second = w.allowance(state)
    assert second["cycles"] == 1500 and w.balance() == 3000  # the first month's carried over
    clock.t = credits.add_months(T0, 2) + 60                # not paid for: nothing, and the first month's gone
    assert w.allowance(state) is None
    assert w.balance() == 1500


def test_moving_up_a_plan_gives_the_difference_and_down_takes_nothing(tmp_path, no_weekly):
    w = credits.Wallet(tmp_path, carried_usd=0, now=Clock(T0 + 60))
    w.allowance(sub_state(plan="16K"))
    more = w.allowance(sub_state(plan="128K"))
    assert more["cycles"] == 3300 - 600 and "rest" in more["note"]
    assert w.allowance(sub_state(plan="48K")) is None
    assert w.balance() == 3300


def test_nothing_is_given_unpaid_lapsed_or_before_it_starts(tmp_path, no_weekly):
    w = credits.Wallet(tmp_path, carried_usd=0, now=Clock(T0 + 60))
    assert w.allowance(sub_state(status="past_due")) is None
    assert w.allowance(sub_state(status="incomplete")) is None
    assert w.allowance({**sub_state(), "paid_until": 0}) is None
    assert w.allowance(sub_state(anchor=T0 + 3600)) is None
    assert w.allowance(sub_state(plan="ZX81")) is None
    assert w.allowance({}) is None
    assert w.balance() == 0


def test_spending_takes_weekly_then_the_plan_then_bought_packs(tmp_path, monkeypatch):
    monkeypatch.setattr(credits, "WEEKLY", 50)
    w = credits.Wallet(tmp_path, carried_usd=0, now=Clock(T0 + 60))
    w.buy("C15")
    w.allowance(sub_state(plan="16K"))
    w.weekly()
    w.hold("r", 2000)
    w.settle("r", 100, {"request": "x"})
    left = {g["source"]: g["left"] for g in w.grants()}
    assert left == {"pack": 500, "plan": 550, "weekly": 0}
    summary = w.summary(limit=1000)
    assert summary["plan_cycles"] == 550 and summary["bought"] == 500 and summary["free"] == 0
    assert summary["limit"] == 1000 and [p["id"] for p in summary["plans"]] == list(credits.PLANS)


# -- plan.json from Stripe's objects --------------------------------------------------------------

def price(plan="48K", billing="monthly") -> dict:
    return {"id": "price_" + plan, "object": "price", "lookup_key": subscriptions.lookup_key(plan, billing),
            "currency": "gbp", "unit_amount": credits.PLANS[plan][billing] * 100,
            "recurring": {"interval": "month" if billing == "monthly" else "year"}}


def subscription(plan="48K", billing="monthly", status="active", new_api=True, sid="sub_1", **more) -> dict:
    end = credits.add_months(T0, 1 if billing == "monthly" else 12)
    item = {"price": price(plan, billing)}
    sub = {"object": "subscription", "id": sid, "customer": "cus_1", "status": status, "billing_cycle_anchor": T0,
           "cancel_at_period_end": False, "metadata": {"person": PERSON, "plan": plan}, **more}
    if new_api:
        item["current_period_end"] = end
    else:
        sub["current_period_end"] = end
    sub["items"] = {"data": [item]}
    return sub


def invoice(sid="sub_1", start=T0, months=1, new_api=True, plan="48K") -> dict:
    line = {"period": {"start": start, "end": credits.add_months(start, months)}}
    inv = {"object": "invoice", "id": "in_1", "status": "paid", "customer": "cus_1", "lines": {"data": [line]}}
    if new_api:
        inv["parent"] = {"subscription_details": {"subscription": sid, "metadata": {"person": PERSON}}}
        line["pricing"] = {"price_details": {"price": "price_" + plan}}
    else:
        inv["subscription"], inv["subscription_details"] = sid, {"metadata": {"person": PERSON}}
        line["price"] = price(plan)
    return inv


def test_lookup_keys_go_both_ways():
    for plan in credits.PLANS:
        for billing in credits.BILLING:
            assert subscriptions.from_lookup_key(subscriptions.lookup_key(plan, billing)) == (plan, billing)
    assert subscriptions.lookup_key("128K+", "annual") == "specdev-128kplus-year"
    assert subscriptions.from_lookup_key("other") is None


@pytest.mark.parametrize("new_api", [True, False])
def test_a_subscription_and_its_paid_invoice_make_the_plan_in_either_order(tmp_path, new_api):
    a, b = tmp_path / "a", tmp_path / "b"
    subscriptions.apply_subscription(a, subscription(new_api=new_api), T0)
    subscriptions.apply_invoice(a, invoice(new_api=new_api))
    subscriptions.apply_invoice(b, invoice(new_api=new_api))
    subscriptions.apply_subscription(b, subscription(new_api=new_api), T0)
    for home in (a, b):
        state = subscriptions.read(home)
        assert (state["plan"], state["billing"], state["status"], state["id"], state["customer"]) == \
            ("48K", "monthly", "active", "sub_1", "cus_1")
        assert state["anchor"] == T0 and state["paid_until"] == credits.add_months(T0, 1)


def test_a_subscription_alone_is_not_paid_for(tmp_path):
    state = subscriptions.apply_subscription(tmp_path, subscription(), T0)
    assert state["paid_until"] == 0
    assert credits.plan_of(state, T0)["id"] == "ZX81"
    paid = subscriptions.apply_subscription(tmp_path, subscription(), T0, paid=True)   # Checkout said it is paid
    assert paid["paid_until"] == credits.add_months(T0, 1)


def test_an_older_event_does_not_undo_a_newer_one(tmp_path):
    subscriptions.apply_subscription(tmp_path, subscription(plan="128K"), T0 + 100)
    subscriptions.apply_subscription(tmp_path, subscription(plan="48K"), T0 + 50)
    assert subscriptions.read(tmp_path)["plan"] == "128K"
    subscriptions.apply_subscription(tmp_path, subscription(plan="48K", status="canceled"), T0 + 200)
    state = subscriptions.read(tmp_path)
    assert state["status"] == "canceled" and credits.plan_of(state, T0)["id"] == "ZX81"


def test_an_annual_plan_gives_a_month_at_a_time(tmp_path, no_weekly):
    subscriptions.apply_subscription(tmp_path, subscription(billing="annual"), T0)
    state = subscriptions.apply_invoice(tmp_path, invoice(months=12))
    assert state["billing"] == "annual" and state["paid_until"] == credits.add_months(T0, 12)
    clock = Clock(T0 + 60)
    w = credits.Wallet(tmp_path, carried_usd=0, now=clock)
    for month in range(12):
        clock.t = credits.add_months(T0, month) + 60
        assert w.allowance(state)["cycles"] == 1500
        assert w.allowance(state) is None
    clock.t = credits.add_months(T0, 12) + 60
    assert w.allowance(state) is None


def test_view_says_when_it_renews_or_ends():
    v = subscriptions.view(sub_state(customer="cus_1"), T0)
    assert v["plan"] == "48K" and v["renews"] == credits.add_months(T0, 1) and v["manage"] and not v["gift"]
    v = subscriptions.view(sub_state(cancel_at_period_end=True), T0)
    assert v["renews"] is None and v["ends"] == credits.add_months(T0, 1)
    assert subscriptions.view({}, T0)["plan"] == "ZX81"


def test_gifts_last_their_months_and_never_replace_a_paid_plan(tmp_path):
    state = subscriptions.gift(tmp_path, "128K", 2, now=T0)
    assert credits.plan_of(state, T0)["id"] == "128K" and state["paid_until"] == credits.add_months(T0, 2)
    subscriptions.end_gift(tmp_path)
    assert credits.plan_of(subscriptions.read(tmp_path))["id"] == "ZX81"
    with pytest.raises(ValueError):
        subscriptions.gift(tmp_path, "ZX81", 1)
    with pytest.raises(ValueError):
        subscriptions.gift(tmp_path, "48K", 0)
    paid = tmp_path / "paid"
    subscriptions.write(paid, {**sub_state(), "paid_until": 4e9})
    with pytest.raises(ValueError):
        subscriptions.gift(paid, "128K", 1)
    with pytest.raises(ValueError):
        subscriptions.end_gift(paid)


# -- through the workspace and Stripe -------------------------------------------------------------

class FakeStripe:
    def __init__(self):
        self.calls, self.sessions = [], {}

    def __call__(self, method, path, fields):
        self.calls.append((method, path, fields))
        if path == "/prices":
            key = fields["lookup_keys"][0]
            found = subscriptions.from_lookup_key(key)
            return {"data": [price(*found)] if found else []}
        if method == "POST" and path == "/checkout/sessions":
            return {"id": "cs_test_new", "url": "https://checkout.stripe.com/c/pay/cs_test_new"}
        if path == "/billing_portal/configurations":
            return {"data": [{"id": "bpc_other", "metadata": {}}, {"id": "bpc_plans", "metadata": {"specdev": "plans"}}]}
        if path == "/billing_portal/sessions":
            return {"url": "https://billing.stripe.com/p/session/x"}
        if path.startswith("/checkout/sessions/"):
            return self.sessions[path.rsplit("/", 1)[1]]
        raise AssertionError(path)


@pytest.fixture
def stripe(monkeypatch, tmp_path):
    fake = FakeStripe()
    monkeypatch.setattr(settings, "DATA", tmp_path)
    monkeypatch.setattr(settings, "STRIPE_TERMS", False)
    monkeypatch.setattr(settings, "POOL", "us-east-1_x")
    monkeypatch.setattr(credits, "WEEKLY", 0)
    monkeypatch.setattr(payments, "_stripe", payments.Stripe("rk_test_x", send=fake))
    yield fake
    payments.forget_key()


def person_ws(home, email="alice@example.com"):
    ws = workspaces.Workspace.__new__(workspaces.Workspace)
    ws.hosted, ws.email, ws.home, ws._free_day = True, email, home, None
    ws.wallet = workspaces.wallet(home)
    return ws


def test_subscribing_goes_to_checkout_for_the_plans_price(stripe, tmp_path):
    ws = person_ws(tmp_path / PERSON)
    assert ws.subscribe("48K", "annual", "https://numbertoobig.com") == "https://checkout.stripe.com/c/pay/cs_test_new"
    method, path, fields = stripe.calls[-1]
    assert fields["mode"] == "subscription" and fields["line_items"] == [{"price": "price_48K", "quantity": 1}]
    assert fields["client_reference_id"] == PERSON and fields["subscription_data"]["metadata"]["person"] == PERSON
    assert fields["customer_email"] == "alice@example.com"
    assert fields["success_url"] == "https://numbertoobig.com/?subscribed={CHECKOUT_SESSION_ID}"
    for bad in (("ZX81", "monthly"), ("64K", "monthly"), ("48K", "weekly")):
        with pytest.raises(workspaces.Refused):
            ws.subscribe(*bad)


def test_a_price_that_does_not_match_the_plan_is_refused(stripe, tmp_path, monkeypatch):
    stale = {**price("48K"), "unit_amount": 1300}
    payments.stripe()._send = lambda method, path, fields: {"data": [stale]}
    with pytest.raises(payments.PaymentError):
        payments.stripe().price("48K", "monthly")


def test_someone_who_pays_already_is_sent_to_the_billing_portal(stripe, tmp_path):
    home = tmp_path / PERSON
    subscriptions.write(home, {**sub_state(), "customer": "cus_1", "paid_until": 4e9})
    ws = person_ws(home)
    assert ws.subscribe("128K", "monthly", "https://x").startswith("https://billing.stripe.com/")
    assert ws.manage("https://x").startswith("https://billing.stripe.com/")
    assert stripe.calls[-1][2] == {"customer": "cus_1", "return_url": "https://x/?plan=1", "configuration": "bpc_plans"}


def test_coming_back_from_checkout_starts_the_plan_and_its_cycles(stripe, tmp_path):
    home = tmp_path / PERSON
    ws = person_ws(home)
    stripe.sessions["cs_test_abcdefgh"] = {
        "object": "checkout.session", "id": "cs_test_abcdefgh", "mode": "subscription", "payment_status": "paid",
        "client_reference_id": PERSON, "metadata": {"person": PERSON, "plan": "48K"}, "customer": "cus_1",
        "created": T0, "subscription": subscription(billing="monthly", billing_cycle_anchor=int(time.time()))}
    sub = stripe.sessions["cs_test_abcdefgh"]["subscription"]
    sub["items"]["data"][0]["current_period_end"] = credits.add_months(sub["billing_cycle_anchor"], 1)
    assert ws.confirm_subscription("cs_test_abcdefgh") == "48K"
    assert stripe.calls[-1][2] == {"expand": ["subscription"]}
    budget = ws.budget()
    assert budget["plan"]["plan"] == "48K" and budget["plan_cycles"] == 1500 and budget["limit"] == 1000
    ws.confirm_subscription("cs_test_abcdefgh")              # again (a reload): no more cycles
    assert ws.budget()["plan_cycles"] == 1500
    stripe.sessions["cs_test_abcdefgh"]["client_reference_id"] = "someone-else"
    with pytest.raises(workspaces.Refused):
        ws.confirm_subscription("cs_test_abcdefgh")


def test_webhook_events_make_the_plan_and_give_the_months_cycles(stripe, tmp_path, monkeypatch):
    now = time.time()
    home = tmp_path / PERSON
    workspaces.wallet(home)
    sub = subscription(billing_cycle_anchor=now)
    sub["items"]["data"][0]["current_period_end"] = credits.add_months(now, 1)
    workspaces.apply_payment_event({"type": "customer.subscription.created", "created": now, "data": {"object": sub}})
    assert credits.Wallet(home).summary()["plan_cycles"] == 0               # not paid yet
    workspaces.apply_payment_event({"type": "invoice.paid", "created": now,
                                    "data": {"object": invoice(start=now)}})
    assert credits.Wallet(home).summary()["plan_cycles"] == 1500
    assert workspaces.buyer_of({"data": {"object": invoice()}}) == PERSON
    assert workspaces.buyer_of({"data": {"object": sub}}) == PERSON
    gone = {**sub, "status": "canceled"}
    workspaces.apply_payment_event({"type": "customer.subscription.deleted", "created": now + 1, "data": {"object": gone}})
    assert credits.plan_of(subscriptions.read(home))["id"] == "ZX81"
    assert credits.Wallet(home).summary()["plan_cycles"] == 1500          # what was given stays until it expires
    assert workspaces.apply_payment_event({"type": "invoice.paid", "data": {"object": {"object": "invoice"}}}) is None


def test_the_plan_sets_request_size_and_projects_at_once(stripe, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "MAX_DESKS", 4)
    home = tmp_path / PERSON
    ws = person_ws(home)
    assert ws.plan["id"] == "ZX81" and ws.max_desks == 1
    subscriptions.gift(home, "128K+", 1)
    assert ws.plan["id"] == "128K+" and ws.max_desks == 4               # never more than the server allows
    ws.wallet.allowance(subscriptions.read(home))
    assert ws.hold("p") == 2500


def test_without_stripe_admins_take_a_plan_free_and_others_cannot(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "DATA", tmp_path)
    monkeypatch.setattr(settings, "POOL", "us-east-1_x")
    monkeypatch.setattr(settings, "STRIPE_KEY", "")
    monkeypatch.setattr(settings, "STRIPE_KEY_PARAM", "")
    monkeypatch.setattr(settings, "FREE_PACKS", False)
    monkeypatch.setattr(settings, "ADMINS", {"boss@example.com"})
    monkeypatch.setattr(credits, "WEEKLY", 0)
    payments.forget_key()
    ws = person_ws(tmp_path / PERSON)
    with pytest.raises(workspaces.Refused):
        ws.subscribe("48K", "monthly")
    boss = person_ws(tmp_path / "local", email="boss@example.com")
    assert boss.subscribe("48K", "monthly") is None
    assert boss.budget()["plan"]["gift"] and boss.budget()["plan_cycles"] == 1500


def test_the_dashboard_counts_plans_and_their_margins(tmp_path, monkeypatch):
    monkeypatch.setattr(credits, "WEEKLY", 0)
    home = tmp_path / PERSON
    credits.Wallet(home, carried_usd=0)
    subscriptions.gift(home, "48K", 1)
    credits.Wallet(home).allowance(subscriptions.read(home))
    p = admin.pricing(tmp_path)
    rows = {r["id"]: r for r in p["plans"]}
    assert list(rows) == ["16K", "48K", "128K", "128K+"]
    assert rows["48K"]["people"] == {"monthly": 0, "annual": 0, "gift": 1}
    assert all(r["monthly"]["margin_share"] > 0.5 for r in rows.values())
    assert p["allowances"] == 1500 and p["owed"]["plan"] == 1500
    assert admin.summary(home, None)["plan"]["plan"] == "48K"


def test_plan_json_is_backed_up():
    from specdev import backup
    assert "plan.json" in backup.PERSON_FILES


def test_the_webhook_lambda_keeps_subscription_events():
    text = (settings.ROOT / "deploy" / "specdev.yaml").read_text(encoding="utf-8")
    for kind in subscriptions.SUBSCRIPTION_EVENTS + subscriptions.INVOICE_EVENTS:
        assert f'"{kind}"' in text and kind in payments.EVENTS


def test_plan_json_survives_a_bad_file(tmp_path):
    (tmp_path / "plan.json").write_text("[1, 2", encoding="utf-8")
    assert subscriptions.read(tmp_path) == {}
    (tmp_path / "plan.json").write_text(json.dumps([1]), encoding="utf-8")
    assert subscriptions.read(tmp_path) == {}


# -- free cycles: the first months, and again to bring people back ------------------------------------

def months_on(n: int, extra: float = 60) -> float:
    return credits.add_months(T0, n) + extra


@pytest.fixture
def weekly(monkeypatch):
    monkeypatch.setattr(credits, "WEEKLY", 50)
    monkeypatch.setattr(credits, "FREE_MONTHS", 3)
    monkeypatch.setattr(credits, "COMEBACK_MONTHS", 3)


def test_weekly_cycles_are_for_the_first_three_months_only(tmp_path, weekly):
    clock = Clock(T0)
    w = credits.Wallet(tmp_path, now=clock)                    # the welcome opens the free period
    assert w.free_until() == credits.add_months(T0, 3)
    clock.t = months_on(2)
    assert w.weekly()["cycles"] == 50 and w.summary()["weekly"] == 50
    clock.t = months_on(3)
    assert w.weekly() is None and w.summary()["weekly"] == 0


def test_someone_away_three_months_is_welcomed_back_with_another_free_period(tmp_path, weekly):
    clock = Clock(T0)
    w = credits.Wallet(tmp_path, now=clock)
    clock.t = months_on(2)
    w.hold("r", 100)
    w.settle("r", 50, {"request": "x"})                        # last request: month 2
    clock.t = months_on(4)
    assert w.comeback() is None                                # out of the free period, but not away long enough
    clock.t = months_on(5)
    back = w.comeback()
    assert back["cycles"] == credits.WELCOME and back["source"] == "comeback" and back["why"] == "away"
    assert w.comeback() is None                                # once
    assert w.weekly()["cycles"] == 50
    assert w.free_until() == pytest.approx(credits.add_months(months_on(5), 3), abs=2)


def test_the_wallet_welcomes_back_on_the_day_not_the_next_week(tmp_path, weekly, monkeypatch):
    """The free cycles are looked at once a day: someone due a welcome back mid-week does not wait for Monday."""
    clock = Clock(T0)
    monkeypatch.setattr(workspaces.time, "gmtime", lambda t=None, real=time.gmtime: real(clock.t if t is None else t))
    ws = person_ws(tmp_path / "alice")
    ws.wallet = credits.Wallet(tmp_path / "w", now=clock)
    clock.t = months_on(1, 2 * credits.DAY)                    # their only request: 2 March
    assert ws.budget()["weekly"] == 50
    ws.wallet.hold("r", 10)
    ws.wallet.settle("r", 5, {"request": "x"})
    clock.t = calendar.timegm((2027, 6, 1, 13, 0, 0))          # a Tuesday, a day short of three months away
    assert ws.budget()["weekly"] == 0
    clock.t += credits.DAY                                     # the Wednesday of the same week
    assert ws.budget()["weekly"] == 50
    given = [g["source"] for g in ws.wallet.grants()]
    assert given[-2:] == ["comeback", "weekly"]
    ws.budget()
    assert len(ws.wallet.grants()) == len(given)               # looking again adds nothing


def test_someone_who_keeps_using_it_unpaid_gets_no_more_free_cycles(tmp_path, weekly):
    clock = Clock(T0)
    w = credits.Wallet(tmp_path, now=clock)
    w.buy("C30")
    for month in range(1, 10):
        clock.t = months_on(month)
        w.hold("r", 10)
        w.settle("r", 5, {"request": "x"})
        assert w.comeback() is None
    assert w.weekly() is None


def test_three_months_after_a_plan_ends_free_cycles_come_back(tmp_path, weekly):
    clock = Clock(T0)
    w = credits.Wallet(tmp_path, now=clock)
    sub = {**sub_state(anchor=months_on(1), months=4), "status": "canceled"}   # paid months 1-5, then cancelled
    for month in range(5, 9):
        clock.t = months_on(month)
        w.hold("r", 10)
        w.settle("r", 5, {"request": "x"})                     # still using what they have: not "away"
    clock.t = months_on(7, 3600)
    assert w.comeback(sub) is None                             # ended month 5: not three months yet
    clock.t = months_on(8, 3600)
    assert w.comeback(sub)["why"] == "plan ended"
    clock.t = months_on(12, 3600)
    w.hold("r", 10)
    w.settle("r", 5, {"request": "x"})
    assert w.comeback(sub) is None                             # that plan's ending brought them back once already


def test_the_page_is_told_when_the_free_period_ends(tmp_path, weekly):
    w = credits.Wallet(tmp_path, now=Clock(T0))
    assert w.summary()["free_until"] == credits.add_months(T0, 3)
    assert "3 months" in credits.PLANS["ZX81"]["note"]


def test_the_setup_script_wants_every_plan_price():
    import importlib.util
    spec = importlib.util.spec_from_file_location("stripe_plans", settings.ROOT / "deploy" / "stripe_plans.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    keys = {w["key"] for w in module.wanted()}
    assert keys == {subscriptions.lookup_key(p, b) for p in credits.PLANS if p != "ZX81" for b in credits.BILLING}
    assert {w["amount"] for w in module.wanted() if w["key"] == "specdev-48k-year"} == {12000}
