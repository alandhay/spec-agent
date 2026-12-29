# To do

## Plans and payments on nonsenseinbasic.co.uk (the `full` site, stack `specdev-full`)

The plans (ZX81–128K+) and the free-cycle changes are merged into `full` and pushed (`e5d83a1`, CI passed).
They are not deployed, and Stripe is not connected to the site yet. Steps and checks: `deploy/PAYMENTS.md`.

- [ ] **Store the site's Stripe key** (you). In Stripe, in test mode, make a restricted key with these permissions:
  - Checkout Sessions: Write
  - PaymentIntents: Read
  - Charges: Read
  - Prices: Read
  - Subscriptions: Read
  - Invoices: Read
  - Customer portal: Write

  Store it without it entering your shell history:
  ```powershell
  $k = Read-Host "Stripe restricted key"; aws ssm put-parameter --region us-east-1 --name /specdev/stripe/secret-key --type SecureString --value $k; Remove-Variable k
  ```
- [ ] **Set up Stripe for the plans** (you; it needs the test secret key `sk_test_…`, asked for and not stored). This makes the prices, the billing portal configuration and the webhook, with the webhook's secret going into SSM.
  ```powershell
  $env:SPECDEV_STACK = "specdev-full"; .venv\Scripts\python.exe deploy/stripe_plans.py --apply
  ```
- [ ] **Update the stack** so the webhook Lambda passes subscription events on: `SPECDEV_STACK=specdev-full python deploy/update_stack.py`. This is an in-place change.
- [ ] **Deploy `full`** to nonsenseinbasic.co.uk: `python deploy/pipeline.py deploy full`. The site is 12 commits behind `full`.
- [ ] **Test with card `4242 4242 4242 4242`:**
  - buying a pack;
  - subscribing (the plan and its cycles arrive);
  - an upgrade in the portal adds the difference;
  - cancelling shows "ends" in the wallet;
  - a test clock moving a month on brings the next allowance;
  - card `4000 0000 0000 0341` gives "payment due" and no new cycles.
- [ ] **Before going live:**
  - put live keys in the same SSM parameters;
  - run `stripe_plans.py --apply` again with a live key;
  - put the terms, refund and privacy pages on the site, then set `SPECDEV_STRIPE_TERMS=1`;
  - decide whether to sell UK-only or worldwide;
  - check which of the DMCC Act 2024 subscription rules are in force (renewal reminders, easy cancelling, cooling-off).

## Things to know when it goes live

- People who joined more than three months ago stop getting free cycles (50 a week for everyone else). They come back after three months away, or three months after a plan ends.
- Free (ZX81) users can have one project working at a time, down from four.

## Pricing

- [x] **Rate card 2027-02** (markup 3× → 5×) with 50 free cycles a week, for a person's first three months (and after a welcome back).
- [ ] **Revisit plan sizes and the wording on packs and plans.** They were set at 3×. A new program is now estimated at 500–2,000 cycles, so "a few small programs" (C15, 500 cycles) and "a couple of programs a month" (16K, 600) promise too much, and the 300 welcome cycles may not finish one program. Running the lead on Haiku (`specdev/OPTIMISE.md`; not deployed yet) roughly halves what a request takes.
- [ ] **Decide plan prices and yearly pricing.** Prices are £5 / £12 / £25 / £50, and yearly is currently 2 months free. At 5× every yearly plan stays above the 2.2× floor, even VAT-registered.
- [ ] **Plan perks still to build:** model choice (48K and up), first in line when busy (128K+), a cap on saved projects.
- [ ] **Bring payments to `main` and the stable site**, when ready (`stripe-payments` + `subscriptions`).
