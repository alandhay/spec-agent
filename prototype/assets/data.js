// Cycles prototype: sample data, the rate card and its pricing, and drawings of Spectrum screens.
// Everything here is made up for the mockup, shaped by the hosted logs (see specdev/CREDITS.md §2).

const CYCLE_USD = 0.01;           // 1 cycle = 1¢ at list price

// ---------------------------------------------------------------------------- the rate card
// Vendor prices are SAMPLES for the mockup: enter the current price sheet before using any of this.
const RATES = {
  version: "2027-01", published: "2027-01-01", markup: 3.0, floor: 2.2,
  classes: {
    quick:    { label: "Quick",    model: "claude-haiku-5-5",  vendor: { input: 1, output: 5,  cache_read: 0.10, cache_write: 1.25 } },
    standard: { label: "Standard", model: "claude-sonnet-5",   vendor: { input: 3, output: 15, cache_read: 0.30, cache_write: 3.75 } },
    deep:     { label: "Deep",     model: "claude-opus-5-5",   vendor: { input: 5, output: 25, cache_read: 0.50, cache_write: 6.25 } },
  },
  emulator_per_minute: 0, minimum_charge: 1,
};
const KINDS = ["input", "output", "cache_read", "cache_write"];

// cycles per million tokens, frozen when the card is published: vendor $ × markup ÷ $ per cycle
function cardRates(card = RATES) {
  const out = {};
  for (const [id, c] of Object.entries(card.classes)) {
    out[id] = {};
    for (const k of KINDS) out[id][k] = Math.round(c.vendor[k] * (c.markup ?? card.markup) / CYCLE_USD);
  }
  return out;
}
// usage: {standard: {input, output, cache_read, cache_write}, ...} -> cycles
function price(usage, card = RATES) {
  const r = cardRates(card); let c = 0;
  for (const [cls, toks] of Object.entries(usage)) for (const k of KINDS) c += (toks[k] || 0) * r[cls][k] / 1e6;
  return Math.max(card.minimum_charge, Math.ceil(c));
}
function rawCost(usage, card = RATES) {
  let d = 0;
  for (const [cls, toks] of Object.entries(usage)) for (const k of KINDS) d += (toks[k] || 0) * card.classes[cls].vendor[k] / 1e6;
  return d;
}

// ---------------------------------------------------------------------------- helpers
const fmt = n => Math.round(n).toLocaleString("en-GB");
const usd = (n, dp = 2) => "$" + n.toLocaleString("en-US", { minimumFractionDigits: dp, maximumFractionDigits: dp });
function rng(seed) { return () => (seed = (seed * 1664525 + 1013904223) % 4294967296) / 4294967296; }
function sizeClass(c) { return c < 100 ? "Sketch" : c < 500 ? "Program" : c < 1500 ? "Game" : "Epic"; }
const SPLIT_NAMES = ["Writing", "Testing on the Spectrum", "Debugging", "Assembling"];
function splitBar(parts) {      // parts: [writing, testing, debugging, assembling] in cycles
  const t = parts.reduce((a, b) => a + b, 0) || 1;
  return `<div class="split" role="img" aria-label="${parts.map((p, i) => `${SPLIT_NAMES[i]} ${fmt(p)} cycles`).join(", ")}">` +
    parts.map((p, i) => p ? `<i class="s${i + 1}" style="flex:${p / t}" title="${SPLIT_NAMES[i]}: ${fmt(p)} cycles"></i>` : "").join("") + `</div>`;
}
function splitLegend(parts) {
  return `<div class="legend">` + parts.map((p, i) => p ? `<span><i class="key s${i + 1}"></i>${SPLIT_NAMES[i]} <b class="num">${fmt(p)}</b></span>` : "").join("") + `</div>`;
}

// ---------------------------------------------------------------------------- one person: projects, a timeline, a wallet
const PROJECTS = [
  { id: "blackjack", name: "Blackjack",            screen: "blackjack", cycles: 1840, steps: 9, updated: "Today 14:12",   split: [420, 1010, 230, 180], current: true },
  { id: "wireframe", name: "Wireframe spinner",    screen: "wireframe", cycles: 2780, steps: 11, updated: "Yesterday",    split: [610, 1460, 520, 190] },
  { id: "tardis",    name: "TARDIS",               screen: "tardis",    cycles: 410,  steps: 4, updated: "Mon",           split: [140, 230, 40, 0] },
  { id: "burgers",   name: "Niko's Burgers loader", screen: "loader",   cycles: 690,  steps: 3, updated: "8 Dec",         split: [180, 470, 40, 0] },
  { id: "spiro",     name: "Spirograph",           screen: "spiro",     cycles: 170,  steps: 2, updated: "4 Dec",         split: [60, 110, 0, 0] },
  { id: "ball",      name: "Rainbow ball",         screen: "ball",      cycles: 280,  steps: 3, updated: "2 Dec",         split: [90, 170, 20, 0] },
  { id: "pirate",    name: "Pirate ship",          screen: "pirate",    cycles: 120,  steps: 2, updated: "29 Nov",        split: [40, 80, 0, 0] },
  { id: "stars",     name: "Starfield",            screen: "stars",     cycles: 12,   steps: 1, updated: "18 Nov",        split: [5, 7, 0, 0] },
];

// the Blackjack project, step by step (each step = one request; frame = the screen it ended on)
const TIMELINE = [
  { at: "10 Dec 19:02", req: "make a blackjack game",                                         cycles: 590, outcome: "ok",     frame: ["blackjack", 0], split: [180, 340, 70, 0],  turns: 20, note: "Text version: deal, hit, stand, dealer draws to 17." },
  { at: "10 Dec 19:20", req: "the ace should count as 1 or 11",                               cycles: 64,  outcome: "ok",     frame: ["blackjack", 0], split: [20, 44, 0, 0],     turns: 4 },
  { at: "11 Dec 20:41", req: "Make blackjack a graphical game - render cards, suits and numbers", cycles: 852, outcome: "ok", frame: ["blackjack", 1], split: [160, 470, 90, 132], turns: 19, note: "Cards drawn with UDGs; suits in red and black." },
  { at: "11 Dec 21:05", req: "deal animation, slide cards in from the deck",                  cycles: 0,   outcome: "refund", frame: ["blackjack", 1], split: [30, 80, 30, 0],  turns: 9, charged: 140, refunded: 140, note: "Couldn't get the timing right in BASIC; nothing changed. Refunded in full." },
  { at: "12 Dec 09:15", req: "add a betting screen with chips",                               cycles: 214, outcome: "ok",     frame: ["blackjack", 2], split: [60, 120, 34, 0],  turns: 8 },
  { at: "12 Dec 09:30", req: "make the chips yellow",                                          cycles: 9,   outcome: "ok",     frame: ["blackjack", 2], split: [4, 5, 0, 0],      turns: 2 },
  { at: "12 Dec 10:02", req: "play a little tune when you win",                               cycles: 41,  outcome: "ok",     frame: ["blackjack", 2], split: [16, 25, 0, 0],    turns: 3 },
  { at: "13 Dec 13:50", req: "show the dealer's hidden card face down",                        cycles: 38,  outcome: "ok",     frame: ["blackjack", 3], split: [10, 22, 6, 0],    turns: 3 },
  { at: "13 Dec 14:12", req: "split pairs into two hands",                                     cycles: 32,  outcome: "running", frame: ["blackjack", 3], split: [8, 18, 6, 0],   turns: 3 },
];

const WALLET = {
  balance: 1240, cap: 500, medianRequest: 95,
  grants: [   // drawn on in this order (soonest expiry first)
    { source: "Daily refill",       cycles: 30,   left: 18,   expires: "Tonight, midnight", kind: "free" },
    { source: "Remix reward",       cycles: 100,  left: 100,  expires: "In 26 days",        kind: "free" },
    { source: "C30 tape",           cycles: 1000, left: 710,  expires: "Never",             kind: "bought", price: "$10.00" },
    { source: "Carried over from your old budget", cycles: 412, left: 412, expires: "Never", kind: "bought" },
  ],
  ledger: [
    { at: "13 Dec 14:12", what: "Blackjack · split pairs into two hands",  cycles: -32, note: "running" },
    { at: "13 Dec 13:50", what: "Blackjack · dealer's hidden card",        cycles: -38 },
    { at: "13 Dec 00:00", what: "Daily refill",                           cycles: +30 },
    { at: "12 Dec 18:31", what: "Reward · someone remixed Rainbow ball",  cycles: +100 },
    { at: "12 Dec 10:02", what: "Blackjack · tune when you win",          cycles: -41 },
    { at: "12 Dec 09:30", what: "Blackjack · chips yellow",               cycles: -9 },
    { at: "12 Dec 09:15", what: "Blackjack · betting screen",             cycles: -214 },
    { at: "11 Dec 21:09", what: "Refund · deal animation didn't work",    cycles: +140 },
    { at: "11 Dec 21:05", what: "Blackjack · deal animation",             cycles: -140 },
    { at: "11 Dec 20:41", what: "Blackjack · graphical cards",            cycles: -852 },
    { at: "11 Dec 20:30", what: "Bought C30 tape · $10.00",              cycles: +1000 },
  ],
  achievements: [
    { name: "First run",        desc: "A program of yours ran on the Spectrum",        got: true,  reward: 25 },
    { name: "Machine code",     desc: "You assembled your first Z80 routine",          got: true,  reward: 50 },
    { name: "On the air",       desc: "You shared a program",                          got: true,  reward: 25 },
    { name: "Remixed",          desc: "Someone else remixed one of your programs",      got: true,  reward: 100 },
    { name: "Epic",             desc: "Finish a project of 1,500 cycles or more",       got: true,  reward: 50 },
    { name: "Hall of fame",     desc: "A shared game played 100 times",                 got: false, reward: 100, progress: "64 / 100 plays" },
  ],
};

const PACKS = [
  { name: "C15", price: 5,  cycles: 500,  bonus: 0 },
  { name: "C30", price: 10, cycles: 1000, bonus: 0 },
  { name: "C60", price: 20, cycles: 2100, bonus: 5 },
  { name: "C90", price: 40, cycles: 4400, bonus: 10 },
];
const card_fee = p => p * 0.029 + 0.30;

// estimate bands, from history (cycles): what the composer shows before sending
const BANDS = {
  tweak:   { label: "Small change",    lo: 5,   hi: 60,   words: ["colour", "color", "yellow", "red", "faster", "slower", "rename", "text", "move", "bigger", "smaller", "tune", "sound", "beep"] },
  fix:     { label: "Fix",             lo: 30,  hi: 200,  words: ["fix", "bug", "wrong", "crash", "doesn't", "broken", "error", "should"] },
  feature: { label: "New feature",     lo: 90,  hi: 320,  words: ["add", "show", "score", "level", "screen", "menu", "split", "two", "animation", "animate"] },
  program: { label: "New program",     lo: 300, hi: 1200, words: ["make a", "write a", "create a", "new program", "game where", "game"] },
  picture: { label: "Picture",         lo: 150, hi: 700,  words: ["image", "picture", "photo", "loading screen", "portrait"] },
};
function estimate(text) {
  const t = " " + text.toLowerCase() + " ";
  if (!text.trim()) return null;
  for (const id of ["picture", "program", "fix", "feature", "tweak"])
    if (BANDS[id].words.some(w => t.includes(w))) return BANDS[id];
  return BANDS.feature;
}

// ---------------------------------------------------------------------------- the business: sample admin data
const ADMIN = (() => {
  const r = rng(7);
  const days = [];
  const start = new Date("2026-11-14");
  for (let i = 0; i < 30; i++) {
    const d = new Date(start); d.setDate(start.getDate() + i);
    const growth = 1 + i / 30, weekend = [0, 6].includes(d.getDay()) ? 1.35 : 1;
    const std = (14 + r() * 9) * growth * weekend, quick = (1.2 + r() * 1.2) * growth, deep = i >= 21 ? (2 + r() * 3) * growth : 0;
    // realised markup per class: standard near target, quick high (cheap), deep falls after the day-22 model swap
    const mk = { quick: 3.4 + r() * .2, standard: 2.9 + r() * .2, deep: 2.35 + r() * .15 };
    const cost = { quick, standard: std, deep };
    const revenue = { quick: quick * mk.quick, standard: std * mk.standard, deep: deep * mk.deep };
    const sum = o => o.quick + o.standard + o.deep;
    days.push({ date: d, label: d.toLocaleDateString("en-GB", { day: "numeric", month: "short" }),
      cost, revenue, costT: sum(cost), revT: sum(revenue),
      free: 2 + r() * 2.5, refunds: r() * 1.6, sales: Math.round((20 + r() * 40) * growth),
      requests: Math.round((40 + r() * 30) * growth * weekend), people: Math.round((9 + r() * 6) * growth) });
  }
  const names = ["Ada", "Ben", "Chloe", "Dev", "Ema", "Finn", "Grace", "Hal", "Isla", "Jon", "Kai", "Lena", "Mo", "Nia", "Oli", "Pia", "Quinn", "Ravi", "Sol", "Tess"];
  const people = names.map((n, i) => {
    const bought = Math.round(r() < .55 ? [500, 1000, 2100, 4400][Math.floor(r() * 4)] * (1 + Math.floor(r() * 2)) : 0);
    const spent30 = Math.round(80 + r() * 2400);
    const liability = bought ? Math.round(bought * (0.1 + r() * .6)) : 0;
    return { name: n + " " + String.fromCharCode(65 + Math.floor(r() * 26)) + ".", bought, liability,
      balance: liability + Math.round(r() * 60), spent30, projects: 1 + Math.floor(r() * 14),
      refunds: Math.round(r() < .3 ? r() * 200 : 0), seen: ["now", "1 h", "3 h", "today", "yesterday", "3 d", "9 d"][Math.floor(r() * 7)],
      flag: i === 4 ? "many refunds" : i === 11 ? "near cap often" : "" };
  });
  // request sizes (cycles), shaped like the hosted logs: median ~105, long tail
  const requests = [];
  for (let i = 0; i < 640; i++) { const z = Math.exp(Math.log(105) + 1.15 * (r() + r() + r() - 1.5) * 1.6); requests.push(Math.round(Math.min(z, 1500))); }
  const projects = { Sketch: { n: 61, median: 38 }, Program: { n: 74, median: 230 }, Game: { n: 29, median: 880 }, Epic: { n: 9, median: 2350 } };
  return { days, people, requests, projects };
})();

// ---------------------------------------------------------------------------- Spectrum screens
const ZX = { black: "#000", blue: "#0000d8", red: "#d80000", magenta: "#d800d8", green: "#00d800", cyan: "#00d8d8", yellow: "#d8d800", white: "#d8d8d8",
  bblue: "#0000ff", bred: "#ff0000", bgreen: "#00ff00", bcyan: "#00ffff", byellow: "#ffff00", bwhite: "#ffffff" };

function zxScreen(canvas, kind, stage = 0, border = true) {
  const W = 256, H = 192, B = border ? 32 : 0;
  canvas.width = W + 2 * B; canvas.height = H + 2 * B;
  const g = canvas.getContext("2d"); g.imageSmoothingEnabled = false;
  const borders = { blackjack: ZX.green, wireframe: ZX.black, tardis: ZX.blue, loader: ZX.red, spiro: ZX.black, ball: ZX.white, pirate: ZX.cyan, stars: ZX.black };
  g.fillStyle = borders[kind] || ZX.black; g.fillRect(0, 0, canvas.width, canvas.height);
  g.save(); g.translate(B, B);
  g.beginPath(); g.rect(0, 0, W, H); g.clip();
  const text = (s, x, y, c = ZX.white, size = 10) => { g.fillStyle = c; g.font = `${size}px "Courier New", monospace`; g.textBaseline = "top"; g.fillText(s, x, y); };
  const r = rng(kind.length * 99 + stage);
  ({
    blackjack() {
      g.fillStyle = stage === 0 ? ZX.black : ZX.green; g.fillRect(0, 0, W, H);
      if (stage === 0) { text("BLACKJACK", 8, 8, ZX.byellow); text("DEALER: K 7  = 17", 8, 32); text("YOU:    A 9  = 20", 8, 48); text("H)IT OR S)TAND?", 8, 72, ZX.bcyan); text("YOU WIN!", 8, 96, ZX.bgreen); return; }
      const card = (x, y, v, red, down) => {
        g.fillStyle = down ? ZX.blue : ZX.bwhite; g.fillRect(x, y, 30, 42);
        if (down) { g.fillStyle = ZX.cyan; for (let i = 0; i < 30; i += 4) g.fillRect(x + i, y, 2, 42); return; }
        text(v, x + 3, y + 3, red ? ZX.red : ZX.black, 10); g.fillStyle = red ? ZX.red : ZX.black;
        g.beginPath(); g.arc(x + 15, y + 24, 6, 0, 7); g.fill();
      };
      text("DEALER", 8, 6, ZX.byellow); card(8, 18, "K", false); card(44, 18, "7", true, stage >= 3);
      text("YOU", 8, 70, ZX.byellow); card(8, 82, "A", true); card(44, 82, "9", false);
      if (stage >= 3) { card(110, 82, "8", true); card(146, 82, "8", false); text("SPLIT", 112, 128, ZX.bwhite); }
      if (stage >= 2) { for (let i = 0; i < 5; i++) { g.fillStyle = i % 2 ? ZX.byellow : ZX.yellow; g.beginPath(); g.arc(214, 150 - i * 5, 12, 0, 7); g.fill(); } text("BET 50", 192, 166, ZX.bwhite); }
      text(stage >= 3 ? "H)IT S)TAND P)SPLIT" : "H)IT  S)TAND", 8, 176, ZX.bwhite);
    },
    wireframe() {
      g.fillStyle = ZX.black; g.fillRect(0, 0, W, H); g.strokeStyle = ZX.bcyan; g.lineWidth = 1;
      const a = .5 + stage * .35, P = [];
      for (const x of [-1, 1]) for (const y of [-1, 1]) for (const z of [-1, 1]) {
        const X = x * Math.cos(a) - z * Math.sin(a), Z = x * Math.sin(a) + z * Math.cos(a), Y = y * Math.cos(.5) - Z * Math.sin(.5), Z2 = y * Math.sin(.5) + Z * Math.cos(.5);
        const s = 60 / (Z2 + 3.2) * 1.6; P.push([128 + X * s, 96 + Y * s]); }
      [[0,1],[0,2],[0,4],[1,3],[1,5],[2,3],[2,6],[3,7],[4,5],[4,6],[5,7],[6,7]].forEach(([i, j]) => { g.beginPath(); g.moveTo(...P[i]); g.lineTo(...P[j]); g.stroke(); });
    },
    tardis() {
      g.fillStyle = ZX.black; g.fillRect(0, 0, W, H);
      for (let i = 0; i < 60; i++) { g.fillStyle = ZX.bwhite; g.fillRect(r() * W, r() * H, 1, 1); }
      g.fillStyle = ZX.blue; g.fillRect(100, 40, 56, 120); g.fillStyle = ZX.bblue; g.fillRect(96, 32, 64, 10); g.fillRect(124, 22, 8, 10);
      g.fillStyle = ZX.byellow; g.fillRect(126, 24, 4, 6);
      g.fillStyle = ZX.bwhite; for (const x of [106, 132]) for (const y of [52]) for (let k = 0; k < 2; k++) g.fillRect(x + k * 11, y, 9, 9);
      g.fillStyle = ZX.black; g.fillRect(104, 44, 48, 6); text("POLICE BOX", 105, 44, ZX.bwhite, 6);
    },
    loader() {
      const cols = [ZX.red, ZX.yellow, ZX.byellow, ZX.bred];
      for (let y = 0; y < H; y += 8) for (let x = 0; x < W; x += 8) { g.fillStyle = cols[(x / 8 + y / 8 + (r() < .2 ? 1 : 0)) % 4]; g.fillRect(x, y, 8, 8); }
      g.fillStyle = ZX.black; g.beginPath(); g.ellipse(128, 96, 70, 30, 0, Math.PI, 0); g.fill(); g.fillRect(58, 104, 140, 8);
      g.beginPath(); g.ellipse(128, 118, 70, 14, 0, 0, Math.PI); g.fill();
      text("NIKO'S", 96, 150, ZX.bwhite, 12); text("BURGERS", 90, 164, ZX.bwhite, 12);
    },
    spiro() {
      g.fillStyle = ZX.black; g.fillRect(0, 0, W, H); g.strokeStyle = ZX.bmagenta || "#ff00ff"; g.lineWidth = 1; g.beginPath();
      for (let t = 0; t < 60; t += .02) { const R = 5, rr = 3, d = 5, x = (R - rr) * Math.cos(t) + d * Math.cos((R - rr) / rr * t), y = (R - rr) * Math.sin(t) - d * Math.sin((R - rr) / rr * t); g.lineTo(128 + x * 11, 96 + y * 11); }
      g.stroke();
    },
    ball() {
      g.fillStyle = ZX.bwhite; g.fillRect(0, 0, W, H);
      const c = [ZX.bred, ZX.byellow, ZX.bgreen, ZX.bcyan, ZX.bblue, "#ff00ff"];
      for (let i = 0; i < 6; i++) { g.fillStyle = c[i]; g.beginPath(); g.arc(128, 96, 70 - i * 11, 0, 7); g.fill(); }
    },
    pirate() {
      g.fillStyle = ZX.cyan; g.fillRect(0, 0, W, 130); g.fillStyle = ZX.blue; g.fillRect(0, 130, W, 62);
      g.fillStyle = ZX.red; g.beginPath(); g.moveTo(60, 120); g.lineTo(196, 120); g.lineTo(180, 145); g.lineTo(76, 145); g.fill();
      g.fillStyle = ZX.black; g.fillRect(126, 40, 4, 80); g.fillStyle = ZX.bwhite; g.beginPath(); g.moveTo(130, 44); g.lineTo(180, 100); g.lineTo(130, 100); g.fill();
      g.fillStyle = ZX.black; g.fillRect(114, 36, 16, 10);
    },
    stars() { g.fillStyle = ZX.black; g.fillRect(0, 0, W, H); for (let i = 0; i < 140; i++) { g.fillStyle = r() < .2 ? ZX.byellow : ZX.bwhite; g.fillRect(r() * W | 0, r() * H | 0, 1, 1); } },
  }[kind] || (() => {}))();
  g.restore();
  return canvas;
}
function zx(kind, stage = 0, border = true, cls = "zx") {
  const c = document.createElement("canvas"); c.className = cls; zxScreen(c, kind, stage, border); return c;
}

// ---------------------------------------------------------------------------- the prototype banner
function protoBar(here, extra = "") {
  const pages = [["index.html", "Overview"], ["workbench.html", "Workbench"], ["project.html", "Project timeline"], ["wallet.html", "Wallet"], ["share.html", "Share page"], ["admin.html", "Management"]];
  const bar = document.createElement("div"); bar.className = "proto";
  bar.innerHTML = `<b>PROTOTYPE</b>` + pages.map(([h, t]) => `<a href="${h}" class="${h === here ? "here" : ""}">${t}</a>`).join("") +
    (extra ? `<span class="sep"></span>${extra}` : "") + `<span style="flex:1"></span><span>sample data</span>`;
  document.body.prepend(bar);
  return bar;
}
