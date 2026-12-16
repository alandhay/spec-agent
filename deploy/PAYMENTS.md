# Buying cycles with Stripe

People buy cassette packs of cycles (`credits.PACKS`: C15–C90, £5–£40) on Stripe's own Checkout page. Card details never reach the instance. Code: `specdev/payments.py`, the payment part of `specdev/workspaces.py` (`credit_session`, `take_back`, `Workspace.top_up` / `confirm_payment`), the `PaymentsHook` Lambda in `deploy/specdev.yaml`. Tests: `tests/test_payments.py`.

## How a purchase goes

```
page --POST /api/topup--> server --Checkout Session--> Stripe's payment page
                                                          |  pays
         /?paid=cs_...  <---------------------------------+
page --POST /api/topup/confirm--> server asks Stripe for the session; paid and theirs? add the pack

Stripe --webhook--> PaymentsHook Lambda (its own URL) --checks signature--> s3://bucket/payments/inbox/<event>.json
                                                       \--> starts the instance if asleep
server janitor, every minute: inbox -> apply -> payments/done/
```

- **Once per payment.** The grant in `ledger.jsonl` records the Checkout Session id, so the return page, a reload and the webhook (Stripe repeats it) add the cycles once.
- **The address proves nothing.** `?paid=` only makes the page ask; the server fetches the session from Stripe and checks it is paid, in pounds, at least the pack's price, and that person's.
- **The webhook goes to a Lambda, not the instance,** because the instance is often asleep and CloudFront cannot pass a signed POST to a Lambda origin. The Lambda only checks the signature, files the event in the bucket and starts the instance.
- **Refunds and disputes** (`charge.refunded`, `charge.dispute.created`) take back the pack's cycles that are not yet spent, in proportion to the amount refunded (`Wallet.revoke`). Spent cycles are not clawed back and a balance never goes below zero. Disputes also need answering in Stripe's dashboard.
- **Statement:** each payment adds the pack to the descriptor, e.g. `NUMTOOBIG* C30 CYCLES`.
- **UK cancellation right.** Stripe's page says, above the Pay button, that the cycles are added straight away and that paying gives up the 14-day right to cancel. With `SPECDEV_STRIPE_TERMS=1` it also asks for agreement to the terms. That needs the terms page's address in Stripe (Settings → Public details) first, or Checkout refuses.

## Secrets

Neither secret is ever in a file, in this repository or on the instance:

| SSM parameter (SecureString, us-east-1) | What | Read by |
|---|---|---|
| `/specdev/stripe/secret-key` | restricted key `rk_test_…` / `rk_live_…` | the instance's role, when the server first needs it |
| `/specdev/stripe/webhook-secret` | the webhook endpoint's signing secret `whsec_…` | the `PaymentsHook` Lambda |

Until the key parameter exists, packs are not on sale: admins (and everyone, with `SPECDEV_FREE_PACKS=1`) get them free, as before. The server reads the key once, so restart it (`python deploy/deploy.py`) after changing it.

## Setting it up (test mode first)

1. **Restricted key.** In Stripe, in **Test mode**, go to Developers → API keys → Create restricted key, and give it these permissions:
   - Checkout Sessions: **Write**
   - PaymentIntents: **Read**
   - Charges: **Read**
   - everything else: None

   Store it without it entering your shell history:
   ```powershell
   $k = Read-Host "Stripe restricted key"; aws ssm put-parameter --region us-east-1 --name /specdev/stripe/secret-key --type SecureString --value $k; Remove-Variable k
   ```
2. **Stack.** Apply `deploy/specdev.yaml` (it adds the Lambda, its URL and role, and the instance's permission to read the key). `update_stack.py` refuses changes that add resources, so this goes through a change set: create it, read it, then execute it.
3. **Webhook.** Copy the stack output `PaymentsWebhookUrl`. In Stripe, go to Developers → Webhooks → Add endpoint, give it that URL and these events:
   - `checkout.session.completed`
   - `checkout.session.async_payment_succeeded`
   - `charge.refunded`
   - `charge.dispute.created`

   Then store its signing secret the same way as the key:
   ```powershell
   $k = Read-Host "Stripe webhook signing secret"; aws ssm put-parameter --region us-east-1 --name /specdev/stripe/webhook-secret --type SecureString --value $k; Remove-Variable k
   ```
4. **Deploy** (`python deploy/deploy.py`). This sets `SPECDEV_STRIPE_KEY_PARAM`, and `SPECDEV_HOSTS` from the stack's `Aliases`, so buyers return to the site they came from.
5. **Try it** with test card `4242 4242 4242 4242` (any future date, any CVC). Check that:
   - the cycles arrive on return;
   - closing the tab on Stripe's success page still adds them within about a minute (the webhook);
   - a refund in the dashboard takes them back;
   - `payments/done/` in the bucket holds the events.

On your own machine, set `SPECDEV_STRIPE_KEY=rk_test_…` and run hosted-style. The return path works without the webhook.

## Before taking real money

- The Stripe account is activated (identity, UK bank account), with the descriptor `NUMBER TOO BIG` / `NUMTOOBIG` and receipts turned on.
- Terms, refund policy and privacy pages are on the site and set in Stripe; then set `SPECDEV_STRIPE_TERMS=1`.
- Decide **UK-only or worldwide.**
  - UK-only: use a Radar rule blocking `:card_country: != 'GB'`.
  - Worldwide: turn on Stripe Tax and register for the EU's non-Union OSS for VAT. The cycles are what was sold, so tax added at checkout does not change them.
- A live restricted key and a live webhook endpoint replace the test ones in the same two SSM parameters. Then restart the server.
