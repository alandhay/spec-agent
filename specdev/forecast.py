"""A month-by-month money forecast for hosted SpecDev: cycles sold, model and AWS costs, profit.

    python -m specdev.forecast                  # 10, 100 and 1,000 active people, 10% growth a month
    python -m specdev.forecast --growth 0.05 --months 36 --start 50
    python -m specdev.forecast --subscribers 0       # packs only, no plans

Every assumption is a constant below, with where it comes from. Money is in pounds; the model and AWS
bill in dollars and is converted at USD_TO_GBP. Standard library only.
"""

from __future__ import annotations

import argparse
import math

# -- from this project -------------------------------------------------------------------------
PACKS = {"C15": (500, 5), "C30": (1000, 10), "C60": (2100, 20), "C90": (4400, 40)}   # cycles, price (£)
COST_PER_CYCLE_USD = 0.01 / 5       # rates.json: a cycle is 1¢ at list with a 5x markup -> ⅕¢ of model time
WELCOME, WEEKLY = 300, 50           # credits.py: free cycles on sign-up (30 days) and each week (no carry-over)
FREE_MONTHS = 3                     # credits.py: weekly cycles only in a person's first months (or after coming back)
PLANS = {"16K": (600, 5, 50), "48K": (1500, 12, 120), "128K": (3300, 25, 250), "128K+": (7000, 50, 500)}
#                                   credits.PLANS: cycles a month, £ a month, £ a year

# -- guesses (change these) ---------------------------------------------------------------------
USD_TO_GBP = 0.79
PACK_MIX = {"C15": 0.30, "C30": 0.35, "C60": 0.25, "C90": 0.10}   # share of packs sold
PAYING_SHARE = 0.03          # of the month's active people, how many buy (freemium tools: 2-5%)
PACKS_PER_PAYER = 1.2        # packs a buyer buys in a month
RETENTION = 0.60             # of last month's active people, how many are active again
WELCOME_USED = 0.60          # share of the welcome grant a new person spends
WEEKLY_WEEKS = 2.5           # weeks a month an active person uses their free weekly cycles
WEEKLY_USED = 0.70           # share of the weekly grant used in those weeks
BOUGHT_SPENT = 0.90          # share of bought cycles that get spent (the rest is breakage)
SUBSCRIBERS = 0.02           # of the month's active people, how many have a plan (on top of the pack buyers)
PLAN_MIX = {"16K": 0.35, "48K": 0.40, "128K": 0.18, "128K+": 0.07}   # share of subscribers on each plan
ANNUAL_SHARE = 0.20          # of subscribers, how many pay yearly (counted here as a twelfth each month)
COMEBACKS = 0.03             # of the month's active people, how many are back after 3 months away (a welcome back)
ALLOWANCE_USED = 0.65        # share of a plan's monthly cycles that get spent (the rest expires)
CARD = (0.020, 0.20)         # Stripe UK, mixed cards: share + fixed per payment (£). Paddle: (0.05, 0.40)
VAT_REGISTERED = False       # True: prices include 20% VAT, so a sixth of revenue is the tax man's
FIXED_GBP = 100              # a month: accountant ~£75, ICO fee, domain, base S3/CloudFront/Lambda
HOURS_PER_PERSON = 4         # hours a month an active person has a desk open (agent + Fuse)
PEAK = 3                     # busiest hour vs the average
# (instance, concurrent desks it holds, $ a month on all the time): t4g on-demand, us-east-1
INSTANCES = [("t4g.medium", 6, 24.5), ("t4g.large", 12, 49), ("t4g.xlarge", 25, 98), ("t4g.2xlarge", 50, 196)]


def pack_averages() -> tuple[float, float]:
    price = sum(PACK_MIX[k] * PACKS[k][1] for k in PACKS)
    cycles = sum(PACK_MIX[k] * PACKS[k][0] for k in PACKS)
    return price, cycles


def server(active: float) -> tuple[str, float]:
    """The instance for this many active people, and its monthly cost in £ (it sleeps when unused)."""
    busy_hours = active * HOURS_PER_PERSON
    peak = busy_hours / 730 * PEAK
    for name, holds, usd in INSTANCES:
        if peak <= holds:
            on = min(1.0, busy_hours / 730 * 4 + 0.05)       # awake share of the month
            return name, usd * on * USD_TO_GBP
    name, holds, usd = INSTANCES[-1]
    n = math.ceil(peak / holds)
    return f"{n}x {name} (needs the multi-server work)", n * usd * USD_TO_GBP


def plan_averages() -> tuple[float, float, float]:
    """A subscriber's average month: revenue (£), card fees (£) and the plan's cycles."""
    revenue = fees = cycles = 0.0
    for name, share in PLAN_MIX.items():
        n, monthly, annual = PLANS[name]
        cycles += share * n
        revenue += share * ((1 - ANNUAL_SHARE) * monthly + ANNUAL_SHARE * annual / 12)
        fees += share * ((1 - ANNUAL_SHARE) * (monthly * CARD[0] + CARD[1]) + ANNUAL_SHARE * (annual * CARD[0] + CARD[1]) / 12)
    return revenue, fees, cycles


def month(active: float, before: float, fresh: float | None = None) -> dict:
    """One month's money. ``fresh``: of the active people, how many joined within FREE_MONTHS (default: the new)."""
    price, cycles = pack_averages()
    new = max(0.0, active - RETENTION * before) if before else active
    payers = active * PAYING_SHARE
    packs = payers * PACKS_PER_PAYER
    subscribers = active * SUBSCRIBERS
    plan_revenue, plan_fees, plan_cycles = plan_averages()
    subs = subscribers * plan_revenue
    gross = packs * price + subs
    vat = gross / 6 if VAT_REGISTERED else 0.0
    fees = packs * (price * CARD[0] + CARD[1]) + subscribers * plan_fees
    to_gbp = COST_PER_CYCLE_USD * USD_TO_GBP
    paid_model = (packs * cycles * BOUGHT_SPENT + subscribers * plan_cycles * ALLOWANCE_USED) * to_gbp
    back = active * COMEBACKS
    in_free = min(active, (new if fresh is None else fresh) + back * FREE_MONTHS)
    free_model = ((new + back) * WELCOME * WELCOME_USED + in_free * WEEKLY * WEEKLY_WEEKS * WEEKLY_USED) * to_gbp
    kind, aws = server(active)
    costs = vat + fees + paid_model + free_model + aws + FIXED_GBP
    return {"active": active, "new": new, "payers": payers, "subscribers": subscribers, "subs": subs, "revenue": gross, "vat": vat, "fees": fees,
            "paid_model": paid_model, "free_model": free_model, "aws": aws, "fixed": FIXED_GBP,
            "profit": gross - costs, "server": kind}


def run(start: float, growth: float, months: int) -> list[dict]:
    rows, before, joined = [], 0.0, []
    for m in range(1, months + 1):
        active = start * (1 + growth) ** (m - 1)
        new = max(0.0, active - RETENTION * before) if before else active
        joined.append(new)
        # those who joined in the last FREE_MONTHS and are still here
        fresh = sum(n * RETENTION ** age for age, n in enumerate(reversed(joined[-FREE_MONTHS:])))
        rows.append({"month": m, **month(active, before, fresh)})
        before = active
    return rows


def show(rows: list[dict], marks: list[int]) -> None:
    print(f"{'month':>5} {'active':>7} {'payers':>6} {'subs':>5} {'plans £':>8} {'revenue':>9} {'model':>8} {'free':>7} {'fees':>6} "
          f"{'VAT':>6} {'AWS':>6} {'fixed':>6} {'profit':>9}  server")
    total = sum(r["profit"] for r in rows)
    for r in rows:
        if r["month"] in marks:
            print(f"{r['month']:>5} {r['active']:>7,.0f} {r['payers']:>6,.0f} {r['subscribers']:>5,.0f} "
                  f"{r['subs']:>8,.0f} {r['revenue']:>9,.0f} "
                  f"{r['paid_model']:>8,.0f} {r['free_model']:>7,.0f} {r['fees']:>6,.0f} {r['vat']:>6,.0f} "
                  f"{r['aws']:>6,.0f} {r['fixed']:>6,.0f} {r['profit']:>9,.0f}  {r['server']}")
    even = next((r["month"] for r in rows if r["profit"] > 0), None)
    print(f"      first profitable month: {even or 'none'}   total over {len(rows)} months: £{total:,.0f}")


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--start", type=float, nargs="*", default=[10, 100, 1000], help="active people in month 1")
    p.add_argument("--growth", type=float, default=0.10, help="growth in active people a month (0.10 = 10%%)")
    p.add_argument("--months", type=int, default=24)
    p.add_argument("--subscribers", type=float, default=SUBSCRIBERS,
                   help="share of active people with a plan (0.02 = 2%%; 0 = packs only)")
    args = p.parse_args(argv)
    globals()["SUBSCRIBERS"] = args.subscribers
    price, cycles = pack_averages()
    print(f"Average pack £{price:.2f} for {cycles:,.0f} cycles; {PAYING_SHARE:.0%} of active people buy "
          f"{PACKS_PER_PAYER} packs a month; growth {args.growth:.0%} a month. £ a month.")
    revenue, fees, cycles = plan_averages()
    print(f"Plans: {args.subscribers:.0%} of active people subscribe, on average £{revenue:.2f} a month for "
          f"{cycles:,.0f} cycles ({ALLOWANCE_USED:.0%} spent), {ANNUAL_SHARE:.0%} paying yearly.\n")
    marks = sorted({1, 6, 12, 18, args.months} & set(range(1, args.months + 1)))
    for start in args.start:
        print(f"Starting at {start:,.0f} active people")
        show(run(start, args.growth, args.months), marks)
        print()


if __name__ == "__main__":
    main()
