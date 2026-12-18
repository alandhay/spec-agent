# Cutting the model cost of a request

Goal: halve the model cost of a typical hosted request (the lead plus the spectrum-coder) without lowering the eval pass rate.

Every lever is a `SPECDEV_*` setting (`specdev/settings.py`, or `THINKING_TOKENS` in `agent.py`). With none of them set, the agent behaves as it did before this work. A unit test checks that both prompts resolve to their old text.

The ones in use are listed in `COST` in `deploy/deploy.py`, which writes them to `/etc/specdev.env`. To turn one off on a running site without deploying code, delete its line from that file and run `sudo systemctl restart specdev`.

## How it was measured

- **Where:** `python deploy/remote_evals.py LABEL [--set SPECDEV_X=v ...] -- --repeat 2` runs this checkout's code on the specdev-full instance, which has Fuse and Bedrock. It runs the 12 eval tasks twice each.
- **What each run records:** tokens by kind, by model and by role (lead or coder), plus the number of fresh coder contexts.
- **Output tokens:** the lead's come from the stream's `message_delta` events. The coder gets the remainder of the request's total.
- **Results:** in `data/evals/remote/LABEL/`. `python -m specdev.evals --rescore FILES` scores them again with the current checks.
- **Prices:** all costs are at the current rate card (`rates.json`), in cycles of 1¢ and in dollars at vendor prices.
- **Noise:** with two runs a task, one failure more or less is noise. The *primes* task fails in every configuration about half the time: the coder's program never finishes in time.
- **Caching in the evals:** the evals run one request after another, so prompts are usually still cached from the run before. Real people's first message usually finds the cache cold. `cache_write` per fresh context is therefore the number to watch for prompt size, not `cache_write` per run.

## Baseline

Both agents on `global.anthropic.claude-sonnet-5`, thinking on (adaptive), as deployed.

| | passed | cycles a run | $ a run | output | cache_read | cache_write | coder contexts |
|---|---|---|---|---|---|---|---|
| baseline | 22/24 | 23.2 | 0.075 | 3,095 | 127,761 | 7,587 | 1.1 |

- **Lead and coder:** cache_write was 3,438 for the lead and 4,149 for the coder; output was 895 and 2,200.
- **A cold context:** the one-task smoke run wrote 14,063 tokens for the lead and 16,044 for the coder.
- **Scoring fix:** the first scoring failed 8 runs that were fine. The program ended with `9 STOP statement` where the check wanted `0 OK`, and the tasks only say "then stops". The scorer now accepts a STOP; one left in part-way still fails on the text checks.

## Step 1: thinking

- **The budget is only on/off.** On current models, Claude Code treats any `max_thinking_tokens` as "adaptive", so 1500 behaves exactly like 4000.
- **0 now really turns thinking off.** `SPECDEV_THINKING_TOKENS=0` now sends `thinking: {"type": "disabled"}`. Before, 0 meant "the default".
- **Effort per agent:** `SPECDEV_LEAD_EFFORT` and `SPECDEV_CODER_EFFORT` set the SDK's `effort` for each agent separately.

| | passed | cycles a run | output |
|---|---|---|---|
| baseline | 22/24 | 23.2 | 3,095 |
| thinking off | 23/24 | 23.9 | 2,995 |

**Saves nothing.** Adaptive thinking was already thinking very little on these tasks. Thinking stays as deployed.
