"""Cycles: the rate card, wallets, and how the agent counts each request's own usage."""

import asyncio
import json
import time
from types import SimpleNamespace

import pytest

from specdev import admin, credits
from specdev.agent import Session

SONNET = "global.anthropic.claude-sonnet-5"
CARD = credits.RateCard({
    "version": "test-1", "cycle_usd": 0.01, "markup": 3.0, "floor": 2.2, "minimum_charge": 1, "default": "deep",
    "classes": {
        "quick": {"match": ["haiku"], "vendor": {"input": 1, "output": 5, "cache_read": 0.1, "cache_write": 1.25},
                  "cycles": {"input": 300, "output": 1500, "cache_read": 30, "cache_write": 375}},
        "standard": {"match": ["sonnet"], "vendor": {"input": 2, "output": 10, "cache_read": 0.2, "cache_write": 2.5},
                     "cycles": {"input": 600, "output": 3000, "cache_read": 60, "cache_write": 750}},
        "deep": {"match": ["opus"], "vendor": {"input": 4, "output": 20, "cache_read": 0.2, "cache_write": 5},
                 "cycles": {"input": 1200, "output": 6000, "cache_read": 60, "cache_write": 1500}},
    }})


# -- the rate card ----------------------------------------------------------------------------

def test_rate_card_prices_by_class_and_rounds_up():
    assert CARD.class_of(SONNET) == "standard" and CARD.class_of("claude-haiku-5-5") == "quick"
    assert CARD.class_of("some-new-model") == "deep"              # unknown: priced as the dearest default
    used = {SONNET: {"output": 1000, "cache_read": 100000}}       # 3 + 6 cycles
    assert CARD.cycles(used) == pytest.approx(9.0)
    assert CARD.charge(used) == 9
    assert CARD.charge({SONNET: {"output": 10}}) == 1             # the minimum charge
    assert CARD.charge({}) == 0
    assert CARD.vendor_usd(used) == pytest.approx(0.03)            # 9 cycles = $0.09 = 3x
    assert CARD.check() == []


def test_rate_card_check_finds_a_price_below_the_floor():
    data = json.loads(json.dumps(CARD.data))
    data["classes"]["deep"]["cycles"]["output"] = 3000            # 1.5x
    assert ["deep output" in p for p in credits.RateCard(data).check()] == [True]


def test_shipped_rate_card_keeps_its_floor():
    card = credits.RateCard.load()
    assert card.check() == [] and card.class_of(SONNET) == "standard"


def test_size_classes_and_where_cycles_went():
    assert [credits.size_of(n) for n in (0, 99, 100, 499, 500, 1500)] == ["Sketch", "Sketch", "Program", "Program", "Game", "Epic"]
    assert credits.spent_on(["Write", "run_program", "run_program", "Agent"], 100) == \
        {"testing": 50, "thinking": 25, "writing": 25}
    assert credits.spent_on([], 10) == {"thinking": 10}


# -- wallets -----------------------------------------------------------------------------------

class Clock:
    def __init__(self, t=1_800_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


def test_a_new_wallet_has_the_welcome_grant(tmp_path):
    clock = Clock()
    wallet = credits.Wallet(tmp_path, now=clock)
    assert wallet.balance() == credits.WELCOME
    clock.t += 31 * credits.DAY
    assert wallet.balance() == 0                                  # the welcome lasts 30 days


def test_old_budgets_carry_over_at_their_selling_value(tmp_path):
    wallet = credits.Wallet(tmp_path, carried_usd=2.5, now=Clock())
    summary = wallet.summary()
    sells_for = round(2.5 * credits.card().markup / credits.card().cycle_usd)   # 1,250 at the 5x card
    assert summary["balance"] == sells_for and summary["bought"] == sells_for  # $2.50 of cost, at its selling value; never expires
    assert credits.Wallet(tmp_path / "x", carried_usd=0, now=Clock()).balance() == 0


def test_spending_takes_the_soonest_to_expire_first(tmp_path, monkeypatch):
    monkeypatch.setattr(credits, "WEEKLY", 50)
    clock = Clock()                                               # a Friday
    wallet = credits.Wallet(tmp_path, carried_usd=0, now=clock)
    wallet.buy("C15")                                             # 500, never expires
    wallet.grant(100, "reward", days=30)
    wallet.weekly()                                               # 50, gone at the end of the week
    assert wallet.weekly() is None                                # once a week
    assert wallet.balance() == 650
    assert wallet.hold("p1", 200) == 200
    assert wallet.available() == 450
    charge = wallet.settle("p1", 170, {"request": "x"})
    assert charge["cycles"] == 170 and list(charge["draws"].values()) == [50, 100, 20]   # weekly, reward, then bought
    left = {g["source"]: g["left"] for g in wallet.grants()}
    assert left == {"pack": 480, "reward": 0, "weekly": 0}
    assert wallet.available() == 480
    clock.t += credits.DAY                                        # Saturday: still the same week
    assert wallet.weekly() is None and wallet.balance() == 480
    clock.t += 3 * credits.DAY                                    # Tuesday: a new week
    assert wallet.weekly() is not None and wallet.balance() == 530


def test_weekly_cycles_do_not_carry_over(tmp_path, monkeypatch):
    monkeypatch.setattr(credits, "WEEKLY", 50)
    clock = Clock()                                               # Friday 08:00 UTC
    wallet = credits.Wallet(tmp_path, carried_usd=0, now=clock)
    grant = wallet.weekly()
    assert grant["week"] == credits.week_of(clock.t)
    assert abs(grant["expires"] % (7 * credits.DAY) - 4 * credits.DAY) < 1   # Monday 00:00 UTC (epoch was a Thursday)
    assert wallet.balance() == 50                                 # none of it spent...
    clock.t = grant["expires"] + 1                                # ...and the week ends
    assert wallet.balance() == 0
    wallet.weekly()
    assert wallet.balance() == 50                                 # a fresh 50, not 100
    monkeypatch.setattr(credits, "WEEKLY", 0)
    assert credits.Wallet(tmp_path / "x", carried_usd=0, now=clock).weekly() is None


def test_a_charge_never_goes_past_the_hold(tmp_path):
    wallet = credits.Wallet(tmp_path, carried_usd=0, now=Clock())
    wallet.grant(50, "admin")
    assert wallet.hold("p1", 500) == 50                           # as many as there are
    charge = wallet.settle("p1", 80, {})
    assert (charge["cycles"], charge["priced"]) == (50, 80) and wallet.balance() == 0
    assert wallet.hold("p2") == 0


def test_holds_are_shared_by_every_wallet_of_a_person(tmp_path):
    a = credits.Wallet(tmp_path, carried_usd=0, now=Clock())
    a.grant(100, "admin")
    a.hold("p1", 60)
    assert credits.Wallet(tmp_path, now=Clock()).available() == 40
    a.release("p1")
    assert credits.Wallet(tmp_path, now=Clock()).available() == 100


def test_refunds_go_back_to_the_grants_once(tmp_path):
    wallet = credits.Wallet(tmp_path, carried_usd=0, now=Clock())
    wallet.grant(100, "admin")
    wallet.hold("p1", 100)
    charge = wallet.settle("p1", 41, {"project": "p1"})
    half = wallet.refund(charge["id"], share=0.5, why="it could not be made to work")
    assert half["cycles"] == 20 and wallet.balance() == 79
    assert wallet.refund(charge["id"]) is None                    # only once
    assert [e["kind"] for e in wallet.history()][:2] == ["refund", "charge"]


def test_grants_must_be_positive(tmp_path):
    with pytest.raises(ValueError):
        credits.Wallet(tmp_path, now=Clock()).grant(0, "admin")


# -- each request's own usage -------------------------------------------------------------------

def result(cost, output, cache_read):
    return SimpleNamespace(total_cost_usd=cost, usage={},
                           model_usage={SONNET: {"costUSD": cost, "inputTokens": 1, "outputTokens": output,
                                                 "cacheReadInputTokens": cache_read, "cacheCreationInputTokens": 0}})


def bare_session():
    session = Session.__new__(Session)
    session._seen_models, session._seen_cost = {}, 0.0
    return session


def test_a_requests_usage_is_its_share_of_the_running_totals():
    session = bare_session()
    first = session._own_usage(result(0.40, 1000, 5000))
    second = session._own_usage(result(0.45, 1200, 9000))       # the SDK's totals carry on across requests
    assert first["cost"] == 0.40 and first["models"][SONNET]["output"] == 1000
    assert second["cost"] == pytest.approx(0.05) and second["models"][SONNET]["output"] == 200
    assert second["tokens"] == {"input": 0, "cache_read": 4000, "cache_write": 0, "output": 200}
    again = session._own_usage(result(0.10, 300, 100))           # a new agent process: counted from nothing
    assert again["cost"] == 0.10 and again["models"][SONNET]["output"] == 300


def test_the_meter_pauses_a_request_at_its_limit():
    session = bare_session()
    session._price = CARD.cycles
    session.limit, session._paused, session._metered, session.spent = 10, False, {}, 0.0
    session._lock = __import__("threading").Lock()
    session._changed = __import__("threading").Condition(session._lock)
    session.version, session.events, session._on_event = 0, [], None
    interrupted = []

    class Client:
        async def interrupt(self):
            interrupted.append(True)

    session._client = Client()
    session.bench = SimpleNamespace(cancel=lambda: None)

    def call(mid, output):
        return SimpleNamespace(usage={"output_tokens": output}, model=SONNET, message_id=mid)

    async def go():
        session._meter(call("a", 1000))                          # 3 cycles
        session._meter(call("a", 1000))                          # the same call again: not counted twice
        assert round(session.spent) == 3 and not session._paused
        session._meter(call("b", 2500))                          # 3 + 7.5 = 10.5: over the limit
        await asyncio.sleep(0)
        assert session._paused and interrupted == [True]
        assert session.events[-1]["kind"] == "paused" and session.events[-1]["cycles"] == 10

    asyncio.run(go())


# -- long prompts (Haiku 5.5 costs more for a call whose prompt is over 100,000 tokens) -------------

HAIKU = "global.anthropic.claude-haiku-5-5"


def haiku_call(mid, prompt, output=1, model=HAIKU):
    return SimpleNamespace(usage={"input_tokens": 1000, "cache_read_input_tokens": prompt - 1000, "output_tokens": output},
                           model=model, message_id=mid)


def test_long_prompt_tokens_cost_the_long_rates():
    card = credits.RateCard.load()
    assert card.long_over(HAIKU) == 100_000 and card.long_over(SONNET) is None
    quick = card.classes["quick"]
    assert all(quick["long"]["vendor"][k] == pytest.approx(5 * quick["vendor"][k]) for k in credits.TOKEN_KINDS)
    usual = {"output": 1000, "cache_read": 300_000}
    part = {HAIKU: {**usual, "long": {"output": 400, "cache_read": 200_000}}}
    assert card.vendor_usd(part) == pytest.approx((600 * 0.5 + 400 * 2.5 + 100_000 * 0.01 + 200_000 * 0.05) / 1e6)
    assert card.cycles(part) == pytest.approx(card.vendor_usd(part) * card.markup / card.cycle_usd)
    assert card.cycles({SONNET: {**usual, "long": usual}}) == card.cycles({SONNET: usual})     # one price: no difference


def test_the_card_check_covers_the_long_rates():
    data = json.loads(json.dumps(credits.RateCard.load().data))
    data["classes"]["quick"]["long"]["cycles"] = data["classes"]["quick"]["cycles"]            # the old mistake
    assert len(credits.RateCard(data).check()) == len(credits.TOKEN_KINDS)


def test_the_meter_judges_each_call_by_its_own_prompt():
    session = bare_session()
    session._price, session.limit, session._paused, session._metered = credits.card().cycles, None, False, {}
    session._lock = __import__("threading").Lock()
    session._changed = __import__("threading").Condition(session._lock)
    session.version = 0
    for call in (haiku_call("a", 60_000), haiku_call("b", 100_000)):      # 160,000 between them, neither over
        session._meter(call)
    assert "long" not in session.metered_models()[HAIKU]
    session._meter(haiku_call("c", 100_001, 7))
    session._meter(haiku_call("c", 100_001, 7))                          # repeated: counted once
    assert session.metered_models()[HAIKU]["long"] == {"input": 1000, "cache_read": 99_001, "cache_write": 0, "output": 7}
    assert session.spent == credits.card().cycles(session.metered_models())


def test_the_final_charge_keeps_the_long_part_and_shares_out_the_output():
    session = bare_session()
    session._metered = {c.message_id: (c.model, c.usage) for c in
                        (haiku_call("a", 60_000, model="claude-haiku-5-5"), haiku_call("b", 150_000, model="claude-haiku-5-5"))}
    session._call_output = {"a": 300, "b": 900}                          # final counts, from the stream
    message = result(0.01, 0, 0)
    message.model_usage = {HAIKU: {"costUSD": 0.01, "inputTokens": 2000, "cacheReadInputTokens": 208_000,
                                   "cacheCreationInputTokens": 0, "outputTokens": 1200}}
    used = session._own_usage(message)
    assert used["models"][HAIKU]["long"] == {"input": 1000, "cache_read": 149_000, "cache_write": 0, "output": 900}
    assert used["tokens"] == {"input": 2000, "cache_read": 208_000, "cache_write": 0, "output": 1200}   # all, once
    assert credits.card().cycles(used["models"]) == pytest.approx(
        credits.card().vendor_usd(used["models"]) * credits.card().markup / credits.card().cycle_usd, rel=0.01)


# -- the admin's figures -----------------------------------------------------------------------

def test_pricing_shows_markup_owed_and_given(tmp_path, monkeypatch):
    monkeypatch.setattr(credits, "_card", CARD)
    now = time.time()
    home = tmp_path / "11111111-2222-3333-4444-555555555555"
    home.mkdir()
    wallet = credits.Wallet(home)                                 # welcome: 300 free
    wallet.buy("C30")
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 60))
    used = {SONNET: {"cost": 0.30, "input": 0, "output": 10000, "cache_read": 1000000, "cache_write": 0}}
    (home / "log.jsonl").write_text(json.dumps({"at": stamp, "request": "x", "seconds": 5, "cost": 0.30,
                                                "models": used, "cycles": 90, "priced": 90}) + "\n")
    p = admin.pricing(tmp_path, now=now)
    assert p["totals"]["charged"] == 90 and p["totals"]["markup"] == 3.0
    assert p["classes"]["standard"]["markup"] == 3.0
    assert p["owed"]["bought"] == 1000 and p["owed"]["usd"] == 10.0
    assert p["given"]["welcome"] == credits.WELCOME
    assert p["bought"]["revenue"] == 10 and p["bought"]["packs"] == {"C30": 1}
    c30 = next(x for x in p["packs"] if x["id"] == "C30")
    # In £: Stripe UK's 2% + 20p of £10, and 1,000 cycles' model time ($3.33) at $1.27 to the pound.
    assert c30["fee"] == 0.40 and c30["cost"] == pytest.approx(2.62, abs=0.01)
    assert c30["margin"] == pytest.approx(10 - 0.40 - 2.62, abs=0.01)


def test_a_share_page_says_how_it_was_built():
    from specdev.share import page
    shown = page("abc", "Snake", "snake.bas", {"cycles": 1840, "size": "Epic", "steps": 9})
    assert "built in 9 steps with 1,840 cycles" in shown and "<b>Epic</b>" in shown
    assert 'class="built"' not in page("abc", "Snake", None)


def test_a_request_that_ends_without_a_result_is_still_recorded():
    session = bare_session()
    done = []
    session._on_done, session._recorded, session.started = done.append, False, time.time() - 5
    session._request, session._tools, session._resume = "make a game", ["Write", "run_program"], "s1"
    session._calls = {"lead": {"a"}, "coder": {"b"}}
    session._metered = {"a": (SONNET, {"output_tokens": 1000, "cache_read_input_tokens": 100000}),
                        "b": ("claude-haiku-5-5", {"input_tokens": 0})}       # a call with nothing counted
    session._record_unfinished()
    session._record_unfinished()                                  # once only
    assert len(done) == 1
    record = done[0]
    assert record["unfinished"] and record["failed"] and record["tools"] == ["Write", "run_program"]
    assert record["models"] == {SONNET: {"input": 0, "cache_read": 100000, "cache_write": 0, "output": 1000}}
    assert CARD.charge(record["models"]) == 9 and record["calls"] == {"lead": 1, "coder": 1}


def test_a_request_with_a_result_is_not_recorded_twice():
    session = bare_session()
    done = []
    session._on_done, session._recorded, session._metered = done.append, True, {"a": (SONNET, {"output_tokens": 5})}
    session._record_unfinished()
    assert done == []


def test_packs_can_be_added_only_by_admins_without_a_payment_step(tmp_path, monkeypatch):
    from specdev import server, settings

    def person(email):
        ws = server.Workspace.__new__(server.Workspace)
        ws.hosted, ws.email, ws.home, ws._free_day = True, email, tmp_path / email, None
        ws.wallet = credits.Wallet(ws.home, carried_usd=0)
        return ws

    monkeypatch.setattr(settings, "ADMINS", {"boss@example.com"})
    monkeypatch.setattr(settings, "FREE_PACKS", False)
    monkeypatch.setattr(credits, "WEEKLY", 0)                    # no free cycles this week, to reach the gate
    alice = person("alice@example.com")
    with pytest.raises(server.Refused):
        alice.top_up("C90")
    assert alice.wallet.balance() == 0 and alice.budget()["buy"] is False
    assert "Ask the workbench's admin" in alice._gate()
    boss = person("boss@example.com")
    boss.top_up("C15")
    assert boss.wallet.balance() == 500 and boss.budget()["buy"] is True
    monkeypatch.setattr(settings, "FREE_PACKS", True)              # a test stack
    alice.top_up("C15")
    assert alice.wallet.balance() == 500


def test_a_request_records_its_tokens_by_role_and_the_coders_contexts():
    session = bare_session()
    session._calls = {"lead": {"a"}, "coder": {"b", "c"}}
    session._roles = {"a": "lead", "b": "coder", "c": "coder"}
    session._contexts = {"toolu_1"}
    session._metered = {"a": (SONNET, {"output_tokens": 10, "cache_creation_input_tokens": 100}),
                        "b": (SONNET, {"output_tokens": 20, "cache_creation_input_tokens": 3000}),
                        "c": (SONNET, {"output_tokens": 5, "cache_read_input_tokens": 3000})}
    split = session._split()
    assert split["calls"] == {"lead": 1, "coder": 2} and split["contexts"] == 1
    assert split["roles"]["lead"] == {"input": 0, "cache_read": 0, "cache_write": 100, "output": 10}
    assert split["roles"]["coder"] == {"input": 0, "cache_read": 3000, "cache_write": 3000, "output": 25}


def test_the_role_split_takes_output_from_the_stream_and_the_result():
    session = bare_session()
    session._calls, session._contexts = {"lead": {"a"}, "coder": {"b"}}, {"t"}
    session._roles = {"a": "lead", "b": "coder"}
    session._metered = {"a": (SONNET, {"output_tokens": 2}), "b": (SONNET, {"output_tokens": 3})}
    session._streamed = {"lead": 400, "coder": 0}
    split = session._split(output=1500)
    assert split["roles"]["lead"]["output"] == 400 and split["roles"]["coder"]["output"] == 1100
