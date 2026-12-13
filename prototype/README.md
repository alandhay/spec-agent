# Cycles prototype

A static mockup of the credit system proposed in `specdev/CREDITS.md`: what a person sees, and the management
dashboard behind it. Sample data only; nothing talks to the server and nothing is saved.

Open `index.html` in a browser (double-click works; or `python -m http.server -d prototype 8770`).
A yellow bar at the top of every page switches between screens; on the workbench it also switches states.

| page | shows |
|---|---|
| `index.html` | the three layers (costs → rate card → wallet), links, a pricing calculator |
| `workbench.html` | balance pill, estimate as you type, live meter, pause at the cap, refund, low balance, cycles on every project |
| `project.html` | a project's build timeline: each request, the screen it ended on, its cycles and where they went |
| `wallet.html` | grants in spending order, cassette packs (C15–C90) with real prices, per-request limit, rewards, history |
| `share.html` | public page: "made in 9 steps, 1,840 cycles", build strip, remix estimate |
| `admin.html` | management: KPIs, revenue vs model cost, markup by class against the floor, rate card editor, model change simulator, pack margins after fees, free cycles, refunds, liability, people |

`assets/data.js` holds the sample rate card (`RATES`, with `cardRates`/`price`/`rawCost`, the logic a real
`specdev/credits.py` would have), the sample person, projects and admin series, and the Spectrum screens (drawn on
canvas). Vendor prices in it are **samples**, not the current price sheet. `assets/charts.js` is a small SVG chart
helper; chart colours are the validated reference palette (dark steps), the workbench's yellow is kept for the UI.
