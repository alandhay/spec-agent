# Cycles: SpecDev's own unit of work (proposal)

Status: largely built (see "Status" at the end for what is not). Before cycles a hosted person had a
budget in **dollars of raw model cost** (`account.json`: `granted`/`spent`, charged from the SDK's
`total_cost_usd` in `Desk._record`). This document proposed replacing what people see with a unit of our own, priced
by us, with the vendor's cost kept behind it.

## 1. Name

Recommended: **Cycles**. A Z80 counts its work in clock cycles (T-states), so the word suits a
Spectrum tool and still means "effort" to someone who has never seen one. It also does not clash
with anything the product shows: *K* and *bytes* already mean memory and program size here.

- Packs named after **cassette lengths**: C15, C30, C60, C90 (bigger tape, more cycles).
- Easter egg: a request's detail can show "≈ 3.5 million T-states" (cycles × 3,500 = one 50 Hz frame).
- Alternatives considered: *Pokes* (cute, but odd as a balance: "you have 300 pokes"),
  *K* / *Bytes* (clash with program size), *Tapes* (too big a unit; better used for pack names).

## 2. What the logs say (hosted, 32 requests, 14 projects, Oct–Dec 2026)

| | raw model cost |
|---|---|
| request, median / p75 / p90 / max | $0.35 / $1.04 / $1.96 / $3.88 |
| project, 10 of 14 | under $1 |
| project, largest two | $7.74, $9.26 |
| tokens | cache read 348k, cache write 137k, output 13k, input <1k |
| emulator time | 2.2 h in total, about $0.07 of EC2 (t4g.medium) |

Three conclusions:
1. The model is about 99% of cost. Charge for model work. Keep an emulator rate in the card,
   but set it to zero for now.
2. Cache reads and writes are most of the tokens, so the rate card must price each token kind
   separately. A single "per token" price would be badly wrong.
3. Requests fall into rough bands, which become the estimates people see (section 6):
   tweak ≈ $0.03–0.20, feature ≈ $0.30–1.00, new game / complex graphics ≈ $1.40–3.90.

## 3. Three layers

```
 cost layer (ours only)          price layer (ours, versioned)          wallet layer (the person's)
 tokens by model & kind  ──►  rate card: cycles per MTok per    ──►  ledger of grants and charges,
 emulator seconds              class per kind, emulator/min           balance in cycles
 raw $ (vendor, informational)  markup lives here                    what the person sees
```

- **Cost layer**: already exists. `agent._usage` records tokens by kind and by model for every
  request in `log.jsonl`. Keep the raw $ too, but only for the admin margin report. The page never
  sees it.
- **Price layer**: a versioned `rates.json` that turns usage into cycles. It prices **tokens, not
  vendor dollars**. That way the customer price changes only when we decide to change it. The
  SDK's `total_cost_usd` is computed from its own price table, which may not match what Bedrock
  (`global.anthropic.*`) actually bills, and may lag a new model. Token counts are the facts.
  The rate card is our policy.
- **Wallet layer**: a person's balance is the sum of their ledger. Every charge records the
  `rates` version that priced it, so any bill can be re-explained later.

### Model classes, not model names

People and the rate card see *classes*. Concrete models are mapped onto them by pattern:

```json
{
  "version": "2027-01",
  "cycle_list_usd": 0.01,
  "target_markup": 3.0,
  "classes": {
    "quick":    {"match": ["*haiku*"],  "per_mtok": {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0}},
    "standard": {"match": ["*sonnet*"], "per_mtok": {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0}},
    "deep":     {"match": ["*opus*"],   "per_mtok": {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0}}
  },
  "emulator_per_minute": 0,
  "minimum_charge": 1
}
```

The zeros are placeholders. Each value is generated once by a small script:
`vendor list price per MTok × target_markup ÷ cycle_list_usd`, taken from the current price
sheet. After that the values are frozen until we choose to revise them. This matches
`admin.family()`, which already groups model ids into Haiku, Sonnet and Opus.

**Long prompts.** Haiku 5.5 costs five times more for a call whose prompt (cached or not) is over 100,000
tokens. A class can have a `long` block with that length and its own rates; each model call is judged by its
own prompt, and a request's record says how many of its tokens were in such calls (`long`, within each model's
counts). The result of a request has only totals, so this comes from the calls the meter saw: anything the
agent process does without reporting a message is priced at the usual rate.

**Upgrading a model** (e.g. the coder moves from Sonnet 5 to a successor):
1. Map the new id to its class. The customer price stays the same.
2. The margin report (section 8) shows the realised markup for that class within a day.
3. If it falls below the floor (say 2.2×), revise that class's rates in a new card version.
   Announce the change 30 days ahead, and change prices at most once a quarter.
   If the new model is cheaper, keep the margin or pass it on as a promotion
   ("C60 now holds 700").

A model that costs more but also finishes jobs in fewer turns can leave the price per *project*
flat. The per-project figures (section 7) are how you see that.

## 4. Markup and the size of a cycle

**1 cycle = 1¢ at list price** (C30 = $3 = 300 cycles), with a **3× markup** on model cost.
A round, fixed exchange rate keeps it honest. EU consumer guidance on bought virtual currencies
(CPC Key Principles, March 2025) expects the real-money price to be shown, and also warns
against using several currencies to obscure it. What the unit hides is the **vendor's** cost,
not the customer's own money.

At 3×, from the logs:

| | raw | cycles |
|---|---|---|
| median request | $0.35 | ~105 |
| small tweak | $0.03 | ~9 |
| p90 request | $1.96 | ~590 |
| typical small project | <$1 | <300 |
| big game | $7.7–9.3 | ~2,300–2,800 |

Margin math (the figures to watch):
- Gross margin before fees: 1 − 1/3 = **67%**.
- Card fees (≈2.9% + 30¢) hurt small packs: about 9% of a $5 pack, about 4% of a $20 pack.
  So the smallest pack should be $5, and bonuses should go on the larger ones.
- Pack bonuses up to 10% bring the margin to about 60% on the best-value pack.
- Free cycles are a cost of acquisition. 300 welcome cycles cost about $1 of model time.
- **Breakage** (bought cycles never spent) is a bonus, not part of the plan. Bought cycles
  are a liability until they are spent (ASC 606: recognise breakage only when it is supported
  by evidence). Talk to an accountant before the first real sale; VAT applies at purchase.

Suggested packs (cycles **bought with money never expire**, which avoids gift-card expiry rules
and the resentment that expiry brings):

| pack | price | cycles | bonus |
|---|---|---|---|
| C15 | $5 | 500 | — |
| C30 | $10 | 1,000 | — |
| C60 | $20 | 2,100 | +5% |
| C90 | $40 | 4,400 | +10% |

Free cycles **do** expire:
- Welcome: 300 cycles on sign-up, valid for 30 days. That is enough for 2–3 small programs.
- Weekly: 50 cycles each week (from Monday 00:00 UTC, `SPECDEV_WEEKLY_CYCLES`), gone at the end of the
  week, so nothing carries over. It covers a tweak or two, so people have a reason to come back without
  anyone feeling punished. (Until Dec 2026 this was 30 a day, which cost about a third of what an
  average active person paid.)

## 5. The ledger

Replace `account.json`'s two dollar totals with grants and charges in cycles (`wallet.json` as a
cache, `ledger.jsonl` as the truth):

```json
{"at": "...", "kind": "grant",  "source": "pack:C30", "cycles": 1000, "expires": null, "payment": "pi_..."}
{"at": "...", "kind": "grant",  "source": "weekly",   "cycles": 50,   "expires": "2027-01-04T00:00Z", "week": "2026-W53"}
{"at": "...", "kind": "hold",   "request": "r123", "cycles": 300}
{"at": "...", "kind": "charge", "request": "r123", "project": "2026...", "cycles": 112,
 "rates": "2027-01", "usage": {"standard": {"cache_read": 41000, "output": 1900, "...": 0}}}
{"at": "...", "kind": "refund", "request": "r123", "cycles": 56, "reason": "failed"}
```

- Spend draws on the grant that **expires soonest** first: weekly, then welcome, then bought.
- **Hold, then settle.** Today `_gate` checks only that `remaining > 0`, so a $2 request can
  start with 1¢ left and leave the balance negative. Instead, hold the person's cap at the start
  and charge the real amount at the end.
- Migration: existing dollar budgets become cycles at list rate (`remaining × 100`), credited as
  a never-expiring "carried over" grant. Nobody loses anything.

## 6. No surprises (the lessons from Cursor and Replit)

Both backlashes in 2025 came from bills people could not predict: Cursor's "unlimited" that
wasn't, and Replit's effort-based checkpoints, which grew when Agent 3 began spawning
sub-agents. SpecDev's lead agent now briefs a coder sub-agent, which is exactly the shape of
spend that surprised Replit's users. So:

1. **An estimate before sending.** Classify the request against history (tweak / feature /
   new program / picture conversion) and show "usually 20–60 cycles". The bands come from the
   person's own past requests once there are enough, otherwise from everyone's.
2. **A cap per request**, 500 cycles by default and adjustable. In the logs, 4 of 32 requests
   would have reached it. At the cap the agent **pauses and asks**: "This is taking longer than
   usual: carry on for up to 500 more?" It should not be stopped silently. The agent is told its
   remaining allowance (as `max_turns` already limits turns, the SDK can limit spend; check the
   installed version's budget option).
3. **A live meter** on the request while it runs: "84 cycles so far". Each agent step already
   arrives as an event, so the running total can come with it.
4. **Refunds for failures.** The log already marks `failed`. Refund 100% of a request that
   errored before doing anything useful. When the agent itself concludes it couldn't make the
   program work, refund 50%, limited to a few times a week.
5. **No overage, ever.** The card is never charged without a click: packs are bought one at a time, and a
   plan (below) charges only its fixed fee, never for what is used beyond its allowance.

## 6a. Plans: a monthly allowance (added 2026-12-18)

Like a Claude subscription: pay monthly or yearly and get cycles every month, or skip it and buy cassettes as
you go; subscribers can top up with cassettes too. Named after the machines (`credits.PLANS`):

| plan | a month | a year (2 months free) | cycles a month | vs. packs (C30: 1,000 for £10) | request limit | projects at once |
|---|---|---|---|---|---|---|
| ZX81 | free | – | 300 welcome + 50 a week for three months | – | 500 | 1 |
| 16K | £5 | £50 | 600 | +20% | 500 | 1 |
| 48K (popular) | £12 | £120 | 1,500 | +25% | 1,000 | 2 |
| 128K | £25 | £250 | 3,300 | +32% | 1,500 | 3 |
| 128K+ | £50 | £500 | 7,000 | +40% | 2,500 | 5 |

- **Allowance.** Each month's cycles are a grant (`source: "plan"`) that lasts that month and one more
  (`ROLLOVER_MONTHS`), so at most two months' worth is ever held. Spending takes the soonest to expire first:
  weekly, then the allowance, then bought packs, which never expire, so a subscriber who tops up never loses
  what they paid for.
- **Given once a month, only while paid.** `Wallet.allowance` keys each month by subscription and month
  number and gives it only while `paid_until` (moved on by each paid invoice) is ahead. Asking again adds
  nothing; moving up mid-month adds the difference; moving down takes nothing back.
- **Yearly plans** are paid up front but the cycles still come a month at a time, which caps what is owed
  and stops a year being spent in a week.
- **Changing and cancelling** happen in Stripe's billing portal: up now (prorated), down and cancel at the
  end of the period; the plan's cycles already given stay until they expire.
- **The other perks** (the request limit and projects at once) last `GRACE_S` (3 days) past the paid
  period while a renewal is collected. The free plan's single project at once is new: before plans
  everyone had `SPECDEV_MAX_DESKS` (4), which is still the most any plan gets.
- **Margins** at the 5× card (2027-02), if a plan's whole allowance is spent (it rarely is): 75–77% not
  VAT-registered, 70–72% registered. Every plan stays above the 2.2× floor ex VAT, yearly ones too (the lowest
  is a yearly 128K+, about 3.1×). The admin dashboard shows each plan's margin (`admin.pricing`).
- **Not built:** model choice and first-in-line when busy, both offered as perks of the bigger plans in the
  proposal; a cap on saved projects.

## 6b. Free cycles: the first three months, and again to bring people back (added 2026-12-18)

The welcome (300 cycles, 30 days) and the weekly cycles (50 a week) are for a person's first `FREE_MONTHS` (3).
After that they stop. They come back as a **welcome back**: another 300 cycles and another three months of
weekly cycles. That happens when either:

- the person has made no request for `COMEBACK_MONTHS` (3), or
- their plan ended that long ago and they have not taken a plan since.

`Wallet.comeback` checks this once a day, when the person's wallet is looked at (`Workspace.budget`). A plan's
ending brings someone back once. Being away can bring them back again, but only after another three months
away. Someone who keeps using the workbench without paying gets no more free cycles after the first three
months. The free plan (ZX81) says so on its card, and the wallet says when the weekly cycles end.

Both lengths are settings (`SPECDEV_FREE_MONTHS`, `SPECDEV_COMEBACK_MONTHS`). People who joined more than three
months before this went live lose their free cycles straight away.

The three-month limit hardly changes the forecast (`python -m specdev.forecast`), because it assumes 60% of people stay each
month, so most active people are in their first three months anyway. The cut saves money in proportion to
how long free users stay: the cost of a short stay is the welcome itself.

## 7. Making cycles feel meaningful: per-project cost you can see

People should come away thinking "this game took 1,240 cycles to build", not "I lost 1,240".
Tie the cost to what was made.

- **Project badge**: project cards in the browser show *"Built with 640 cycles"* next to the
  thumbnail. `project.json` already accumulates `cost`. Add `cycles` beside it.
- **Build timeline** (the headline feature): a project's history as a strip of steps. Each step
  shows the request text, its cycles, and the **screen it ended on**. The run frames already
  kept in `runs/` and the versions in `history/` supply that, and any step can be restored.
  The cost becomes a story of the program growing.
- **Where the cycles went**, per request, as one stacked bar: *writing* (Write/Edit),
  *testing on the Spectrum* (run_program, screenshot, read_screen, press_keys), *debugging*
  (debug_program), *assembling*. Split each request's cycles by its share of tool calls. It is
  rough but honest, and the logs already list the tools.
- **Size classes** for finished projects, from the logs: *Sketch* (<100), *Program* (100–500),
  *Game* (500–1,500), *Epic* (1,500+). This gives people a sense of scale, and new projects a
  benchmark.
- **On share pages**: "Made in SpecDev in 7 steps, 840 cycles", and a **Remix** button with an
  estimate ("a variation of this usually takes 100–200 cycles").
- **Rewards for outcomes, never for spending**: first program that runs, first machine code,
  first shared game, a game someone else remixed. Each can give 25–100 free (expiring) cycles.
  A *spend*-based reward would push people to waste cycles, which is also the kind of pressure
  the EU guidance targets.
- **The person's own dashboard**: a library-wide total ("12 programs, 4,300 cycles"), cycles per
  project over time, and balance plus estimated "small requests left" (balance ÷ their median
  request). That last figure means more to people than a bare number.

## 8. Managing cost and margin (admin)

Add to the usage dashboard (`admin.stats()`), per day and per model class:

- cycles charged (revenue at list rate) vs raw cost, and the **realised markup** for each
  class against the floor (alert below 2.2×);
- free cycles spent (acquisition cost), refunds, and the outstanding liability (bought cycles
  not yet spent);
- cycles per finished project by size class, which shows whether a model change made projects
  cheaper or dearer to build, independently of the per-token price.

The levers, in the order to pull them: prompt and caching efficiency (most tokens are cache
reads), choice of model per role (e.g. lead on a quicker class, coder on standard), class rate
revisions, then pack sizes and bonuses.

## 9. Changes to the code

| where | change |
|---|---|
| `specdev/credits.py` (new) | `RateCard` (load/version `rates.json`, `price(usage) -> cycles`), `Wallet` (ledger, hold/settle/grant/refund, expiry order), migration from `account.json` |
| `server.py` | `_record` charges cycles via `Wallet.settle`; `_gate` holds the cap; `budget()` returns cycles, packs and estimate bands; `top_up` → Stripe Checkout and a webhook that grants on payment; `/api/admin/*` grants in cycles |
| `agent.py` | per-request allowance passed to the session; running usage put on events for the live meter |
| `projects.py` | `cycles` in `project.json`; per-request cycles kept with each `history/` version for the timeline |
| `static/index.html` | balance pill in cycles, estimate before sending, live meter, project badge, build timeline, "where it went" bar |
| `static/admin.html` | margin by class, liability, free/refund spend; raw $ only here |
| `share.py` | cycles and step count on share pages, remix estimate |

Suggested order: (1) `credits.py` + ledger + migration, behind a flag, with the dollar view kept
for admins; (2) hold/settle and the per-request cap; (3) badge, timeline, estimates; (4) payments;
(5) rewards and the daily refill.

## Sources

- Credit units across app builders (Lovable credits, Bolt tokens, Replit effort, Base44 messages): https://intelligenttools.co/blog/ai-app-builder-pricing-2026 , https://coworker.ai/blog/lovable-pricing
- Cursor's 2025 change and refunds: https://www.wearefounders.uk/cursors-pricing-disaster-the-full-timeline-of-how-an-ai-coding-darling-burned-its-most-loyal-users/ , https://www.solvimon.com/blog/token-economics
- Replit's effort-based pricing backlash: https://www.theregister.com/software/2025/09/18/replit-infuriating-customers-with-surprise-cost-overruns/1006671
- Setting a credit rate, margins, breakage as upside: https://leanopstech.com/blog/ai-credit-based-pricing/ , https://hub.causo.ai/guides/how-to-price-ai-product-token-costs-margins-2026
- Breakage accounting (ASC 606): https://dart.deloitte.com/USDART/home/codification/revenue/asc606-10/roadmap-revenue-recognition/chapter-8-step-5-determine-when/8-8-customers-unexercised-rights-breakage
- EU CPC Key Principles on virtual currencies: https://techinsights.linklaters.com/post/102k6t4/game-changer-eu-introduces-consumer-protection-guidance-for-in-game-virtual-curr
- Suno daily credits, Midjourney GPU-time units: https://help.suno.com/en/articles/2643713 , https://eesel.ai/blog/midjourney-pricing

## Status (2026-12-13)

Built: `credits.py` (rate card, wallet ledger, packs, welcome/weekly grants, holds, settle, refunds, carry-over),
`rates.json` (card 2027-01; vendor prices must be checked against the current price sheet before going live),
per-request usage taken from the SDK's running totals, the live meter and pause at the per-request limit with a
"Carry on" button, the cycles pill and wallet sheet, estimates as you type, project cycles, size class and
"where it went" split, cycles in the history list, and the admin dashboard's cycles section.

Real payments are built: Stripe Checkout, in pounds (`payments.py`, `deploy/PAYMENTS.md`).
Not built yet: outcome rewards, the automatic 50% refund when the
agent cannot make something work (an admin can refund by hand through `Wallet.refund`), the share page's
cycles and remix estimate, and the model-change simulator.
