const $ = id => document.getElementById(id);
const log = $("log"), input = $("input");
const IDEAS = [
  "Print the times tables from 1 to 9 in a neat coloured grid",
  "A bouncing ball that leaves a rainbow trail",
  "A number guessing game with sound effects",
  "Draw a spirograph pattern in several colours",
  "A starfield that scrolls sideways",
  "Draw the Mandelbrot set, slowly, in eight colours",
  "A digital clock with big block digits",
  "Play a short tune with BEEP and show the notes as it goes",
  "A maze generator that draws a new maze each run",
  "Conway's Game of Life on a small grid",
  "A sunset over the sea with a striped sun",
  "Snake, steered with Q A O P",
  "A bar chart of the first ten Fibonacci numbers",
  "Hangman with a small built-in word list",
  "A kaleidoscope of random symmetric lines",
  "A lunar lander game with fuel and gravity",
  "Print a calendar for any month and year I type in",
  "Draw a Union Jack that fills the screen",
  "A reaction-time tester that scores me in milliseconds",
  "A sine wave scroller with a message riding on it",
  "Noughts and crosses against the computer",
  "A fireworks display with sound",
  "Draw a 3D wireframe cube and rotate it",
  "A Morse code trainer that beeps what I type",
  "A simple paint program: move a cursor and draw",
  "The Sierpinski triangle, drawn with the chaos game",
  "A fruit machine with three spinning reels",
  "A typing tutor that times how fast I type a sentence",
  "Draw a spider's web with DRAW and CIRCLE",
  "A countdown and rocket launch animation",
];
const PLACEHOLDER = "What should it build?", QUEUE_PLACEHOLDER = "Add something while it works — it'll be queued…";
let generation = 0, after = 0, running = false, started = null, busyText = "", project = null;
let currentFile = null, pinned = false, fileStamp = {};
let shownFiles = [], filesJson = "", filesDirty = true;  // the file list as last pushed; redraw it when set

function el(tag, cls, text) {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (text !== undefined) node.textContent = text;
  return node;
}

async function post(path, body) {
  const r = await fetch(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body || {}) });
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(data.error || r.statusText);
  return data;
}
// Problems are shown in a strip at the top of the page, which goes away by itself or when clicked.
function notice(text) {
  const strip = el("div", "notice", text);
  strip.onclick = () => strip.remove();
  document.body.append(strip);
  setTimeout(() => strip.remove(), 8000);
}
const tell = err => notice(err.message);
const ago = t => {
  const s = Date.now() / 1000 - t;
  return s < 90 ? "just now" : s < 5400 ? Math.round(s / 60) + "m ago" : s < 129600 ? Math.round(s / 3600) + "h ago" : Math.round(s / 86400) + "d ago";
};

function showEmpty() {
  const box = el("div", "empty");
  box.append(el("h3", "", "What should it build?"),
    el("p", "", "Describe a ZX Spectrum program. The agent writes it, runs it on the emulator, and fixes it until it works."));
  const ideas = el("div", "ideas");
  // Four of them, different every time.
  for (const idea of [...IDEAS].sort(() => Math.random() - 0.5).slice(0, 4)) {
    const b = el("button", "", idea);
    b.onclick = () => { input.value = idea; send(); };
    ideas.append(b);
  }
  box.append(ideas);
  log.replaceChildren(box);
}

// -- the agent's steps ---------------------------------------------------------------------
// Each tool call is a row: a coloured bar for its kind, a label, and its result on the right.
// Consecutive calls share one block; reads of files collapse into one "+N reads" row.
const BAR = { green: "var(--zx-green)", red: "var(--zx-red)", cyan: "var(--zx-cyan)", yellow: "var(--zx-yellow)",
              magenta: "var(--zx-magenta)", grey: "var(--idle)", coder: "var(--accent)" };
const READS = ["Read", "Glob", "Grep"];
let steps = {}, group = null, readsRow = null, explainNext = null, lastStepLabel = "";

const base = path => String(path || "").split(/[\\/]/).pop();
function editLabel(inp) {
  const m = /^\s*(\d+)\s/.exec(inp.old_string || "");
  return m ? "EDIT line " + m[1] : "EDIT " + base(inp.file_path);
}
function editValue(inp) {
  const a = (inp.old_string || "").split(/(\W+)/), b = (inp.new_string || "").split(/(\W+)/);
  if (a.length === b.length) {
    const diff = a.map((t, i) => [t, b[i]]).filter(([x, y]) => x !== y);
    if (diff.length === 1 && diff[0][0].trim() && diff[0][1].trim()) return diff[0][0] + " → " + diff[0][1];
  }
  const changed = lineDiff(inp.old_string || "", inp.new_string || "").filter(l => l.kind === "add").length;
  return changed === 1 ? "1 change" : Math.max(changed, 1) + " changes";
}
const lines = text => String(text || "").split("\n").filter(l => l.trim()).length;
function describe(name, inp) {
  switch (name) {
    case "Write": return { label: "WRITE " + base(inp.file_path), bar: "green", value: lines(inp.content) + " lines" };
    case "Edit": return { label: editLabel(inp), bar: "green", value: editValue(inp) };
    case "run_program": return { label: "RUN", bar: "green", value: "" };
    case "debug_program": return { label: "DEBUG", bar: "green", value: (inp.breakpoints || []).length + " breakpoints" };
    case "read_screen": return { label: "READ SCREEN", bar: "cyan", value: "" };
    case "screenshot": return { label: "SCREENSHOT", bar: "cyan", value: "" };
    case "press_keys": return { label: "KEYS", bar: "yellow", value: (inp.keys || []).join(" ") };
    case "play_test": return { label: "PLAY-TEST", bar: "yellow", value: inp.script || "" };
    case "type_text": return { label: "TYPE", bar: "yellow", value: JSON.stringify(inp.text || "") };
    case "assemble": return { label: "ASSEMBLE " + base(inp.file), bar: "green", value: "" };
    case "remember": return { label: "REMEMBER", bar: "magenta", value: inp.note || "" };
    case "forget": return { label: "FORGET", bar: "magenta", value: "note " + inp.number };
    case "Agent": return { label: "CODER", bar: "coder", value: inp.description || "" };
    case "describe_project": return { label: "DESCRIBE PROJECT", bar: "magenta", value: inp.name || "" };
    case "new_project": return { label: "NEW PROJECT", bar: "magenta", value: inp.name || "" };
    default: return { label: name.replace(/_/g, " "), bar: "grey", value: "" };
  }
}
// A report is good when the program finished as it should: 0 OK, 9 STOP, or a BREAK the agent pressed itself.
function reportOk(report, step) {
  if (!report || report.startsWith("(")) return false;
  if (/^(0 OK|9 STOP)/.test(report)) return true;
  if (/^D BREAK/.test(report) && step) {
    const prev = step.el.previousElementSibling;
    const keys = prev && prev.step && prev.step.name === "press_keys" ? prev.step.input.keys || [] : [];
    return keys.some(k => /BREAK|CAPS_SHIFT\+SPACE/i.test(k));
  }
  return false;
}

function makeStep(name, inp, id) {
  const d = describe(name, inp);
  const node = el("div", "step pending");
  const row = el("button", "row");
  const bar = el("i", "bar"), lbl = el("span", "lbl", d.label), val = el("span", "val", "now");
  row.append(bar, lbl, val);
  // What it was asked (and, for a file it wrote, the text) opens with a click; what came back is always shown.
  const details = el("div", "details"); details.hidden = true;
  const body = el("div", "body");
  const shown = Object.assign({}, inp);
  for (const key of ["content", "new_string", "old_string"]) if (shown[key]) shown[key] = shown[key].length + " characters";
  details.append(el("div", "label", "Asked"), el("pre", "", JSON.stringify(shown, null, 1)));
  if (inp.content) details.append(el("pre", "", inp.content));
  row.onclick = () => { details.hidden = !details.hidden; };
  node.append(row, details, body);
  const step = { id, name, input: inp, el: node, bar, val, body, details, d };
  node.step = step;
  lastStepLabel = d.label;
  return step;
}

function addTool(e) {
  if (!group || log.lastElementChild !== group || group.within !== e.within) {
    foldGroups();                              // the blocks before this one are finished: each folds to a line
    group = el("div", "steps" + (e.within ? " sub" : "")); group.within = e.within; readsRow = null; log.append(group);
  }
  missionStep(e.name);
  if (READS.includes(e.name)) {   // reads of files collapse into one row
    if (!readsRow || group.lastElementChild !== readsRow.el) {
      readsRow = makeStep("reads", {}, null);
      readsRow.el.classList.remove("pending");
      readsRow.bar.style.background = BAR.grey;
      readsRow.details.replaceChildren();
      readsRow.count = 0;
      group.append(readsRow.el);
    }
    readsRow.count += 1;
    readsRow.el.querySelector(".lbl").textContent = "+" + readsRow.count + (readsRow.count === 1 ? " read" : " reads");
    readsRow.val.textContent = base(e.input.file_path || e.input.path) || e.input.pattern || "";
    readsRow.details.append(el("div", "label", e.name + " " + (e.input.file_path ? base(e.input.file_path) : e.input.pattern || "")));
    steps[e.id] = { reads: readsRow };
    return;
  }
  const step = makeStep(e.name, e.input, e.id);
  step.at = e.at;
  group.append(step.el);
  steps[e.id] = step;
  if (!replaying && ["run_program", "debug_program"].includes(e.name)) snapshotSources();   // what this run ran
  if (!replaying && e.name === "play_test") playAgentKeys(scriptSteps(e.input.script));
  if (!replaying && e.name === "press_keys") playAgentKeys(pressSteps(e.input.keys, e.input.hold_frames));
  const file = fileOf(e.name, e.input);
  if (file && !pinned) { currentFile = file; fileStamp = {}; filesDirty = true; }
}

function addResult(e) {
  const found = steps[e.id];
  if (!found) return;
  if (found.reads) { if (e.error) found.reads.body.append(el("pre", "", e.text || "failed")); return; }
  const step = found;
  step.el.classList.remove("pending");
  step.doneAt = e.at;
  if (["play_test", "press_keys"].includes(step.name)) stopAgentKeys();
  const report = (/^report: (.*)$/m.exec(e.text || "") || [])[1];
  let value = step.d.value, colour = step.d.bar, ok = !e.error;
  if (step.name === "run_program" || step.name === "debug_program") {
    ok = !e.error && reportOk(report, step);
    value = e.error ? (e.text || "failed").split("\n")[0] : report && !report.startsWith("(") ? report : "no report";
    colour = ok ? "green" : "red";
    addRun(step, report || (e.error ? "failed" : "no report"), ok, e.frame);
    if (!ok) explainNext = step;
    noteReport(report, ok, base(step.input.file_path || step.input.file));
  } else if (step.name === "play_test") {
    // The agent's play-test: did the screen move, and did anything look wrong? Its animation joins the runs.
    const moved = /changed between (\d+) of (\d+)/.exec(e.text || "");
    const warning = (/^WARNING: (.*)$/m.exec(e.text || "") || [])[1];
    ok = !e.error && !warning;
    value = e.error ? (e.text || "failed").split("\n")[0] : warning || (moved ? "moved in " + moved[1] + " of " + moved[2] + " frames" : "played");
    colour = ok ? "green" : "red";
    addRun(step, e.error ? "play-test failed" : "play-test" + (warning ? ": " + warning : ""), ok, e.frame);
  } else if (step.name === "read_screen") value = (e.text || "").split("\n").filter(l => /^\s*\d+\|.*\S/.test(l)).length + " lines";
  else if (step.name === "screenshot") value = (e.images || []).length === 1 ? "1 image" : (e.images || []).length + " images";
  else if (step.name === "assemble") {
    value = e.error ? (e.text || "").split("\n").find(l => /error/i.test(l)) || (e.text || "failed").split("\n")[0]
                    : ((/(\d+) bytes/.exec(e.text || "") || [])[1] || "?") + " bytes";
    colour = e.error ? "red" : "green";
  } else if (e.error) { colour = "red"; value = (e.text || "failed").split("\n")[0]; }
  step.bar.style.background = BAR[colour];
  if (colour !== "grey") step.el.style.setProperty("--bar-colour", BAR[colour]);
  step.val.textContent = value;
  step.val.title = value + (step.at && e.at ? "  ·  took " + (e.at - step.at).toFixed(1) + " s" : "");
  const place = report !== undefined && /\.bas$/i.test(base(step.input.file_path || step.input.file)) ? placeOf(report) : null;
  if (place) {                                 // the report names a line: click to see it in the listing
    step.val.classList.add("linked"); step.val.title += "  ·  click to see line " + place.line;
    step.val.onclick = ev => { ev.stopPropagation(); jumpTo(place.line); };
  }
  if (!ok && mission && ["run_program", "debug_program", "play_test"].includes(step.name)) mission.errors += 1;
  step.el.classList.toggle("good", ok && ["run_program", "debug_program", "play_test"].includes(step.name));
  step.el.classList.toggle("bad", !ok);
  // A file written or changed says only that it was; that stays with the details. Everything else shows.
  const into = !e.error && ["Write", "Edit"].includes(step.name) ? step.details : step.body;
  into.append(el("div", "label", e.error ? "Problem" : "Result"));
  const text = (e.text || "").replace(/^\[Image: source: [^\]\n]*\]\s*$/gm, "")          // where the tooling kept the picture
    .replace(/\s*agentId: \S+\s*(<usage>[\s\S]*?<\/usage>)?\s*$/, "").trim();                 // the coder's bookkeeping
  if (text) into.append(el("pre", report !== undefined ? "screen" : "", text));
  for (const src of e.images || []) { const img = el("img"); img.src = src; img.alt = "Screenshot"; into.append(img); }
  if (report !== undefined) showReport(report, ok);
}

function addEvent(e) {
  if (log.querySelector(".empty")) log.replaceChildren();
  if (e.kind === "tool") return addTool(e);
  if (e.kind === "result") return addResult(e);
  if (e.kind === "user") {
    const box = el("div", "msg user");
    if (e.image) { const img = el("img"); img.src = "/api/file?name=" + encodeURIComponent(e.image); box.append(img); }
    box.append(e.text || "");
    log.append(box);
    explainNext = null;
    mission = { at: e.at, reached: new Set(["Brief"]), now: "Brief", runs: 0, errors: 0, done: false };
  } else if (e.kind === "text") {
    if (explainNext) {                         // the agent's first sentence after a failed run explains it
      const why = el("div", "why", (/^[^.!?\n]*[.!?]?/.exec(e.text.trim()) || [""])[0]);
      explainNext.el.insertBefore(why, explainNext.details);
      explainNext = null;
    }
    log.append(el("div", "msg text" + (e.within ? " sub" : ""), e.text));
  } else if (e.kind === "thinking") {
    const t = el("div", "msg thinking" + (e.within ? " sub" : ""), e.text);
    t.onclick = () => t.classList.toggle("open");
    log.append(t);
  } else if (e.kind === "error") log.append(el("div", "msg error", e.text));
  else if (e.kind === "paused") {
    const row = el("div", "msg paused", "Paused at " + fmt(e.cycles) + " cycles, the limit for one request.");
    const go = el("button", "", "Carry on");
    go.onclick = () => { go.disabled = true; input.value = "Carry on where you left off."; send(); };
    row.append(go);
    log.append(row);
  } else if (e.kind === "done") {
    const cycles = e.cycles != null ? "  ·  " + fmt(e.cycles) + (e.cycles === 1 ? " cycle" : " cycles")
                 : e.cost ? "  ·  $" + e.cost.toFixed(2) : "";
    log.append(el("div", "msg done" + (e.error ? " error" : ""),
      (e.paused ? "Paused" : e.error ? "Stopped: " + (e.text || "the agent ended with an error") : "Finished") +
      "  ·  " + e.seconds + " s  ·  " + e.turns + " steps" + cycles + (e.error && e.cycles === 0 ? " (not charged)" : "")));
    if (mission) Object.assign(mission, { done: true, now: "Done", seconds: e.seconds, cycles: e.cycles });
    if (mission) mission.reached.add("Done");
    group = null; foldGroups();
    loadRail();                                // the project's picture may have changed
  }
}

function fileOf(name, inp) {
  const path = inp.file_path || inp.file;
  if (!path || !["Write", "Edit", "run_program", "assemble", "debug_program"].includes(name)) return null;
  const b = base(path);
  return /\.(bas|asm|inc)$/i.test(b) ? b : null;
}

// What the agent is part-way through: its reply as it is written, and the call it is composing
// (one pulsing yellow row: "WRITING primes.bas"). Redrawn on every update and replaced by the finished item.
const liveBox = el("div", "live");
function showLive(blocks) {
  liveBox.replaceChildren();
  for (const b of blocks) {
    if (b.kind === "tool") {
      const file = (/"(?:file_path|file)"\s*:\s*"([^"]*)"/.exec(b.text) || [])[1];
      const label = ["Write", "Edit"].includes(b.name) ? "WRITING " + (base(file) || "") :
        b.name === "run_program" ? "RUNNING " + (file || "") : b.name === "Agent" ? "BRIEFING THE CODER" : (b.name || "tool").replace(/_/g, " ");
      const step = makeStep(b.name || "tool", {}, null);
      step.el.querySelector(".lbl").textContent = label;
      lastStepLabel = label;
      // The arguments arrive as unfinished JSON; show the file text inside it as text.
      const m = /"(?:content|new_string)"\s*:\s*"/.exec(b.text);
      const body = (m ? b.text.slice(m.index + m[0].length) : b.text).replace(/\\n/g, "\n").replace(/\\"/g, '"').replace(/\\\\/g, "\\");
      step.body.replaceChildren(el("pre", "", body.split("\n").slice(-14).join("\n")));
      const wrap = el("div", "steps"); wrap.append(step.el);
      liveBox.append(wrap);
    } else if (b.kind === "text" && b.text.trim()) {
      liveBox.append(el("div", "msg text", b.text));
    } else if (b.kind === "thinking") {
      liveBox.append(el("div", "msg thinking", b.text.trim() || "…"));
    }
  }
  if (liveBox.childElementCount) log.append(liveBox); else liveBox.remove();
}

// -- runs this session: a picture of the screen at the end of each of the agent's runs ----------
let runs = [], viewingRun = null;
function addRun(step, report, ok, frame) {
  runs.push({ n: runs.length + 1, report, ok, frame, step });
  drawRuns();
}
function drawRuns() {
  $("runs").hidden = !runs.length;
  const fixes = runs.filter((r, i) => r.ok && i > 0 && !runs[i - 1].ok).length;
  $("runCount").textContent = runs.length + (runs.length === 1 ? " run" : " runs") + (fixes ? " · " + fixes + (fixes === 1 ? " fix" : " fixes") : "");
  const strip = $("runStrip");
  strip.replaceChildren();
  runs.forEach((r, i) => {
    const latest = i === runs.length - 1;
    const b = el("button", "run " + (r.ok ? "good" : "bad") + (viewingRun === r.n || (viewingRun === null && latest) ? " on" : latest ? "" : " past"));
    const pic = el("div", "pic");
    if (r.frame) { const img = el("img"); img.src = r.frame; img.alt = "Run " + r.n; pic.append(img); }
    b.append(pic, el("span", "cap", r.report));
    b.title = "Run " + r.n + ": " + r.report;
    b.onclick = () => viewRun(r);
    b.onmouseenter = () => r.step.el.classList.add("hl");
    b.onmouseleave = () => { r.step.el.classList.remove("hl"); $("scrub").hidden = true; if (pic.lastChild && pic.lastChild.tagName === "B") pic.lastChild.remove(); };
    if (r.frame && r.step.name === "play_test" && "ImageDecoder" in window) {
      b.title += "  ·  move across it to play through the recording";
      b.onmousemove = ev => scrub(r.frame, pic, ev);
    }
    strip.append(b);
  });
  if (running) {
    const next = el("div", "run next"); next.append(el("div", "pic", "next…"));
    strip.append(next);
  }
  strip.scrollLeft = strip.scrollWidth;
}
function viewRun(r) {
  if (!r.frame) return notice("There is no picture of that run.");
  viewingRun = r.n;
  $("runFrame").src = r.frame; $("runFrame").hidden = false; $("tv").hidden = true; $("tvOff").hidden = true;
  $("backLive").hidden = false;
  showReport(r.report, r.ok);
  const folded = r.step.el.closest(".steps.folded");
  if (folded) { folded.classList.remove("folded"); drawMinimap(); }
  r.step.el.scrollIntoView({ block: "nearest" });
  drawRuns();
}
$("backLive").onclick = () => {
  viewingRun = null;
  $("runFrame").hidden = true; $("backLive").hidden = true;
  $("tv").hidden = !$("tv").src; $("tvOff").hidden = !!$("tv").src;
  const last = runs[runs.length - 1];
  if (last) showReport(last.report, last.ok);
  drawRuns();
};
function showReport(report, ok) {
  const place = placeOf(report);
  $("lastReport").hidden = !report;
  $("lastReport").textContent = "● " + (report && !report.startsWith("(") ? report : "no report") + (place ? "  →" : "");
  $("lastReport").className = "report " + (ok ? "good" : "bad") + (place ? " linked" : "");
  $("lastReport").title = place ? "Show line " + place.line + " in the listing" : "";
  $("lastReport").dataset.line = place ? place.line : "";
}
$("lastReport").onclick = ev => { const line = +$("lastReport").dataset.line; if (line) { ev.stopPropagation(); jumpTo(line); } };
$("lastReport").onmousedown = ev => { if ($("lastReport").dataset.line) ev.preventDefault(); };   // not a click to type

// -- the project browser ------------------------------------------------------------------------
// Every project (one program each), most recently used first: Favourites at the top, then each folder (a
// name a project carries; collapsible), then the projects in none. Click a project to open it; hover for what
// it is; right-click for rename, favourite, move to a folder and delete; drag one onto a folder or Favourites.
// Collapses to a column of pictures.
let railing = null, railData = null, dragged = null;
const closedFolders = new Set((() => { try { return JSON.parse(localStorage.getItem("specdev-closed") || "[]"); } catch (err) { return []; } })());
function loadRail() {
  railing = railing || (async () => {
    try {
      railData = await (await fetch("/api/projects")).json();
      drawRail();
    } catch (err) { /* the list is a convenience: try again on the next change */ }
  })().finally(() => { railing = null; });
  return railing;
}
async function arrange(path, body) {         // a change to the list, then the list again
  try { await post(path, body); } catch (err) { tell(err); }
  await loadRail();
}
function drawRail() {
  if (!railData) return;
  const rail = $("rail"), find = $("projectFilter").value.trim().toLowerCase();
  const folders = railData.folders || [];
  rail.replaceChildren();
  if (find) {
    const found = railData.projects.filter(p => [p.name, p.summary, p.folder, ...p.files].join(" ").toLowerCase().includes(find));
    found.forEach(p => rail.append(projectRow(p)));
    if (!found.length) rail.append(el("div", "railNone", "No project matches."));
    return;
  }
  const favourites = railData.projects.filter(p => p.favourite);
  const loose = railData.projects.filter(p => !p.favourite && !folders.includes(p.folder));
  if (favourites.length) rail.append(section("★ Favourites", favourites, { favourite: true }));
  for (const name of folders) rail.append(section(name, railData.projects.filter(p => !p.favourite && p.folder === name), { folder: name }));
  if (folders.length || favourites.length) rail.append(section("Projects", loose, { loose: true }));
  else loose.forEach(p => rail.append(projectRow(p)));
  if (!railData.projects.length) rail.append(el("div", "railNone", "No projects yet."));
}
function section(title, list, kind) {
  const box = el("div", "sect" + (kind.folder && closedFolders.has(kind.folder) ? " closed" : ""));
  const head = el("button", "sect-head");
  head.append(el("span", "caret", "▼"), el("span", "", title), el("span", "count", String(list.length)));
  head.onclick = () => {
    const key = kind.folder || title;
    closedFolders.has(key) ? closedFolders.delete(key) : closedFolders.add(key);
    try { localStorage.setItem("specdev-closed", JSON.stringify([...closedFolders])); } catch (err) {}
    box.classList.toggle("closed");
  };
  if (closedFolders.has(kind.folder || title)) box.classList.add("closed");
  if (kind.folder) head.oncontextmenu = ev => { ev.preventDefault(); folderMenu(kind.folder, ev.clientX, ev.clientY); };
  // Dropping a project here files it: Favourites pins it; a folder (or Projects, for none) moves it there.
  box.ondragover = ev => { if (dragged) { ev.preventDefault(); box.classList.add("drop"); } };
  box.ondragleave = ev => { if (!box.contains(ev.relatedTarget)) box.classList.remove("drop"); };
  box.ondrop = async ev => {
    ev.preventDefault(); box.classList.remove("drop");
    const p = dragged; dragged = null;
    if (!p) return;
    if (kind.favourite) return arrange("/api/project/favourite", { id: p.id, on: true });
    if (p.favourite) await post("/api/project/favourite", { id: p.id, on: false }).catch(tell);
    arrange("/api/project/move", { id: p.id, folder: kind.folder || "" });
  };
  box.append(head);
  list.forEach(p => box.append(projectRow(p)));
  if (!list.length && kind.folder) box.append(el("div", "none", "Empty: drag projects here"));
  return box;
}
function projectRow(p) {
  const item = el("div", "proj" + (p.id === railData.current ? " current" : ""));
  const row = el("div", "row");
  const go = el("button", "open-project");
  go.setAttribute("aria-label", p.name);
  const pic = el("div", "thumb");
  if (p.thumb) { const img = el("img"); img.src = "/api/thumb?id=" + p.id + "&t=" + p.updated; img.alt = ""; pic.append(img); }
  else pic.textContent = p.name.split(/\s+/)[0].slice(0, 6);
  const holder = el("span", "pic");
  holder.append(pic);
  const desk = (railData.desks || {})[p.id];
  if (desk) {
    const dot = el("span", "dot " + desk);
    dot.title = desk === "working" ? "Its agent is at work" : "Its emulator and agent are ready";
    holder.append(dot);
  }
  const label = el("span", "label");
  const program = p.files.find(f => /\.bas$/i.test(f));
  const name = el("b", "", p.name);
  if (p.favourite) name.prepend(el("span", "star", "★"));      // first, so a long name cut short keeps it
  label.append(name, el("small", "", (program ? program + "  ·  " : "") + ago(p.used)));
  go.append(holder, label);
  go.onclick = () => openProject(p.id);
  go.oncontextmenu = ev => { ev.preventDefault(); projectMenu(p, ev.clientX, ev.clientY); };
  row.append(go);
  row.onmouseenter = () => showTip(p, row);
  row.onmouseleave = hideTip;
  go.onfocus = () => showTip(p, row);
  go.onblur = hideTip;
  item.draggable = true;
  item.ondragstart = ev => { dragged = p; hideTip(); item.classList.add("dragging"); ev.dataTransfer.setData("text/plain", p.name); };
  item.ondragend = () => { dragged = null; item.classList.remove("dragging"); };
  item.project = p;
  item.append(row);
  return item;
}
function openProject(id) {
  hideTip();
  if (railData && id !== railData.current) post("/api/project/open", { id }).catch(tell);
}

// The right-click menus.
function showMenu(items, x, y) {
  const menu = $("projectMenu");
  menu.replaceChildren();
  for (const it of items) {
    if (it === "-") { menu.append(el("div", "sep")); continue; }
    if (it.head) { menu.append(el("div", "head", it.head)); continue; }
    const b = el("button", it.cls || "", it.label);
    b.setAttribute("role", "menuitem");
    b.onclick = () => { hideMenu(); it.run(); };
    menu.append(b);
  }
  hideTip();
  menu.hidden = false;
  menu.style.left = Math.min(x, innerWidth - menu.offsetWidth - 8) + "px";
  menu.style.top = Math.min(y, innerHeight - menu.offsetHeight - 8) + "px";
  menu.style.bottom = "auto";
  (menu.querySelector("button") || menu).focus();
}
function hideMenu() { $("projectMenu").hidden = true; }
document.addEventListener("mousedown", ev => { if (!$("projectMenu").contains(ev.target)) hideMenu(); });
document.addEventListener("keydown", ev => { if (ev.key === "Escape") hideMenu(); });
$("rail").addEventListener("scroll", hideMenu);
function projectMenu(p, x, y) {
  const folders = railData.folders || [];
  const items = [];
  if (p.id !== railData.current) items.push({ label: "Open", run: () => openProject(p.id) });
  items.push({ label: "Rename", run: () => renameInPlace(p) });
  items.push({ label: p.favourite ? "Remove from favourites" : "Add to favourites",
               run: () => arrange("/api/project/favourite", { id: p.id, on: !p.favourite }) });
  items.push("-", { head: "Move to folder" });
  for (const f of folders) items.push({ label: (p.folder === f ? "✓ " : "") + f, cls: "indent",
                                        run: () => arrange("/api/project/move", { id: p.id, folder: f }) });
  if (p.folder) items.push({ label: "No folder", cls: "indent", run: () => arrange("/api/project/move", { id: p.id, folder: "" }) });
  items.push({ label: "New folder…", cls: "indent", run: async () => {
    const name = await ask("New folder", { value: "", ok: "Create" });
    if (!name) return;
    try { await post("/api/folder/new", { name }); } catch (err) { return tell(err); }
    arrange("/api/project/move", { id: p.id, folder: name.trim().replace(/\s+/g, " ") });
  } });
  if ((railData.desks || {})[p.id] && p.id !== railData.current) {
    items.push("-", { label: (railData.desks[p.id] === "working" ? "Stop its agent and session" : "Stop session"),
                      run: () => arrange("/api/project/stop", { id: p.id }) });
  }
  items.push("-", { label: "Delete…", cls: "danger", run: () => deleteProject(p) });
  showMenu(items, x, y);
}
function folderMenu(name, x, y) {
  showMenu([
    { label: "Rename folder", run: async () => {
      const to = await ask("Rename folder", { value: name, ok: "Rename" });
      if (to && to !== name) arrange("/api/folder/rename", { name, to });
    } },
    { label: "Delete folder…", cls: "danger", run: async () => {
      const yes = await ask("Delete the folder " + name + "?", { text: "The projects in it are kept; they move out of the folder.", ok: "Delete folder", danger: true });
      if (yes) arrange("/api/folder/delete", { name });
    } },
  ], x, y);
}
$("newFolder").onclick = async () => {
  const name = await ask("New folder", { value: "", ok: "Create" });
  if (name) arrange("/api/folder/new", { name });
};
function renameInPlace(p) {
  const item = [...$("rail").querySelectorAll(".proj")].find(n => n.project && n.project.id === p.id);
  const label = item && item.querySelector(".label b");
  if (!label || document.body.classList.contains("narrow")) {   // no room to edit in place: ask instead
    return ask("Rename project", { value: p.name, ok: "Rename" }).then(name => name && arrange("/api/project/rename", { id: p.id, name }));
  }
  const field = el("input", "renameInput");
  field.value = p.name; field.maxLength = 48;
  label.replaceWith(field);
  field.focus(); field.select();
  let done = false;
  const finish = save => {
    if (done) return; done = true;
    const name = field.value.trim();
    if (save && name && name !== p.name) arrange("/api/project/rename", { id: p.id, name }); else drawRail();
  };
  field.onkeydown = ev => { ev.stopPropagation(); if (ev.key === "Enter") finish(true); if (ev.key === "Escape") finish(false); };
  field.onblur = () => finish(true);
  field.onclick = ev => ev.stopPropagation();
}
async function deleteProject(p) {
  const yes = await ask("Delete " + p.name + "?", {
    text: "Its program, pictures and conversation are removed from your projects." + (p.id === railData.current ? " Another project opens in its place." : ""),
    ok: "Delete", danger: true });
  if (yes) arrange("/api/project/delete", { id: p.id });
}

// A small dialog in the page: a question with OK/Cancel, or a name to type. Resolves to the name, true, or null.
let asking = null;
function ask(title, { value = null, text = "", ok = "OK", danger = false } = {}) {
  if (asking) asking(null);
  $("askTitle").textContent = title;
  $("askText").textContent = text; $("askText").hidden = !text;
  const field = $("askInput");
  field.hidden = value === null; field.value = value || "";
  $("askOk").textContent = ok; $("askOk").className = danger ? "danger" : "primary";
  $("askBox").hidden = false;
  (value === null ? $("askOk") : field).focus();
  if (value !== null) field.select();
  return new Promise(done => {
    asking = answer => { asking = null; $("askBox").hidden = true; done(answer); };
    $("askOk").onclick = () => asking(value === null ? true : (field.value.trim() || null));
    $("askCancel").onclick = () => asking(null);
    $("askBox").onclick = ev => { if (ev.target === $("askBox")) asking(null); };
    field.onkeydown = ev => { if (ev.key === "Enter") $("askOk").click(); };
    $("askBox").onkeydown = ev => { if (ev.key === "Escape") asking(null); };
  });
}

const when = t => new Date(t * 1000).toLocaleString([], { day: "numeric", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit" });
function showTip(p, row) {
  if (matchMedia("(max-width: 900px)").matches || !$("projectMenu").hidden || dragged) return;
  const tip = $("projectTip");
  tip.replaceChildren(el("b", "", p.name + (p.favourite ? "  ★" : "")));
  tip.append(el("p", "", p.summary && p.summary !== p.name ? p.summary : "No description yet: the agent writes one when it builds the program."));
  if (p.files.length) tip.append(el("span", "files", p.files.join("  ")));
  const dates = el("div", "dates");
  dates.append(el("span", "", "Created"), el("span", "", when(p.created)), el("span", "", "Modified"), el("span", "", when(p.updated)));
  if (p.folder) dates.append(el("span", "", "Folder"), el("span", "", p.folder));
  const desk = (railData.desks || {})[p.id];
  dates.append(el("span", "", "Session"), el("span", "", desk === "working" ? "agent at work" : desk ? "emulator and agent ready"
                                                     : "stopped (starts when opened)"));
  if (p.cycles) dates.append(el("span", "", "Built with"), el("span", "", fmt(p.cycles) + " cycles  ·  " + sizeOf(p.cycles)));
  tip.append(dates);
  const split = Object.entries(p.spent_on || {}).filter(([, v]) => v > 0).sort((a, b) => b[1] - a[1]);
  if (split.length) {                          // where the project's cycles went, by what the agent was doing
    const total = split.reduce((a, [, v]) => a + v, 0), bar = el("div", "split-bar"), key = el("div", "split-key");
    for (const [k, v] of split) {
      const [label, colour] = SPLIT[k] || [k, "var(--faint)"];
      const seg = el("i"); seg.style.flex = String(v); seg.style.background = colour; bar.append(seg);
      const item = el("span", "", label + " " + Math.round(100 * v / total) + "%"); item.style.setProperty("--c", colour); key.append(item);
    }
    tip.append(bar, key);
  }
  const box = row.getBoundingClientRect(), rail = $("rail").getBoundingClientRect();
  tip.style.left = (rail.right + 12) + "px";
  tip.hidden = false;
  tip.style.top = Math.max(8, Math.min(box.top, innerHeight - tip.offsetHeight - 8)) + "px";
}
function hideTip() { $("projectTip").hidden = true; }
$("projectFilter").oninput = drawRail;
$("rail").onscroll = hideTip;
function setNarrow(on) {
  document.body.classList.toggle("narrow", on);
  $("collapseRail").textContent = on ? "»" : "«";
  $("collapseRail").title = on ? "Show the project list" : "Show only the pictures";
  try { localStorage.setItem("specdev-narrow", on ? "1" : ""); } catch (err) {}
}
$("collapseRail").onclick = () => setNarrow(!document.body.classList.contains("narrow"));
try { setNarrow(localStorage.getItem("specdev-narrow") === "1"); } catch (err) {}

// -- updates from the server ------------------------------------------------------------------------
// Everything the page shows of the agent comes on one long response, a frame of JSON each time
// something changes: new events, then the status, the reply being written, budget, project and files.
let replaying = false, desksJson = "";
function update(data) {
  replaying = data.generation !== generation;
  if (replaying) {  // another project (or the first load): start the page again
    generation = data.generation; after = 0; steps = {}; group = null; explainNext = null;
    runs = []; viewingRun = null; $("backLive").hidden = true; $("runFrame").hidden = true; drawRuns(); $("lastReport").hidden = true;
    currentFile = null; pinned = false; fileStamp = {}; edit(false);
    mission = null; runBase = {}; errorAt = null; stopAgentKeys();
    $("tv").hidden = true; $("tvOff").hidden = false;
    showEmpty();
    loadRail();
  }
  project = data.project;
  if (project && document.activeElement !== $("projectRename")) $("projectName").textContent = project.name;
  if (project) $("projectName").title = (project.summary ? project.summary + "\n\n" : "") + "Click to rename";
  $("projectSub").textContent = project && project.cycles ? fmt(project.cycles) + " cycles  ·  " + project.size : "";
  $("projectSub").title = project ? splitText(project.spent_on) : "";
  shareLink = project ? project.share : null;
  $("shareLive").hidden = !shareLink;
  $("adminLink").hidden = !(project && project.admin);
  if (project && project.email) {
    const parts = project.email.split("@")[0].split(/[._-]+/).filter(Boolean);
    $("avatar").textContent = (parts.length > 1 ? parts[0][0] + parts[1][0] : project.email.slice(0, 2)).toUpperCase();
    $("who").textContent = project.email;
  }
  liveBox.remove();
  const atBottom = log.scrollHeight - log.scrollTop - log.clientHeight < 80;
  for (const e of data.events) { addEvent(e); after = e.n + 1; }
  showLive(data.live || []);
  if ((data.events.length || (data.live || []).length) && atBottom) log.scrollTop = log.scrollHeight;
  const wasRunning = running;
  running = data.running; started = data.started; busyText = data.busy || ""; meter = data.meter || null;
  if (running !== wasRunning) drawRuns();
  showStatus();
  $("stop").hidden = !running;
  $("send").textContent = running ? "Queue" : "Send";
  if (!attachment) input.placeholder = running ? QUEUE_PLACEHOLDER : PLACEHOLDER;
  $("busy").textContent = busyText;
  showBudget(data.budget);
  const desks = JSON.stringify(data.desks || {});
  if (desks !== desksJson) { desksJson = desks; loadRail(); }   // a project started, finished or stopped work
  const listed = JSON.stringify(data.files || []);
  if (listed !== filesJson || filesDirty) { filesJson = listed; shownFiles = data.files || []; files(); }
  drawMission(); drawMinimap(); drawStageSide();
}

function showStatus(state) {
  const pill = $("status");
  document.body.classList.toggle("working", !state && running);    // the stripe runs
  if (state === "asleep" || state === "unreachable") {
    pill.className = "pill " + state;
    $("statusText").textContent = state === "asleep" ? "Asleep — wakes on send" : "Server not reachable";
    return;
  }
  pill.className = "pill" + (running ? " working" : "");
  const what = (busyText || lastStepLabel || "").toLowerCase();
  $("statusText").textContent = running
    ? "Working" + (what ? " · " + what : "") + " · " + Math.max(0, Math.round(Date.now() / 1000 - started)) + " s" +
      (meter ? " · " + fmt(meter.cycles) + (meter.limit != null ? " / " + fmt(meter.limit) : "") + " cycles" : "") : "Idle";
}
setInterval(() => { if (running && connected) { showStatus(); drawMission(); drawStageSide(); } }, 1000);

let connected = false;
async function follow() {
  for (;;) {
    try {
      const r = await fetch(`/api/events.stream?generation=${generation}&after=${after}`);
      asleep = auth !== null && r.status >= 500;  // hosted, the machine stops itself when unused
      if (!r.ok) throw new Error("no stream");
      connected = true;
      await readFrames(r, frame => update(JSON.parse(new TextDecoder().decode(frame))), () => true);
    } catch (err) { /* said below */ }
    connected = false;
    showStatus(asleep ? "asleep" : "unreachable");
    await pause(1500);
  }
}

// -- the top bar ---------------------------------------------------------------------------------
// Renaming the project: click its name.
$("projectName").onclick = () => {
  $("projectRename").value = $("projectName").textContent;
  $("projectName").hidden = true; $("projectRename").hidden = false; $("projectRename").select();
};
async function rename(save) {
  const name = $("projectRename").value.trim();
  $("projectRename").hidden = true; $("projectName").hidden = false;
  if (save && name && name !== $("projectName").textContent) {
    $("projectName").textContent = name;
    try { await post("/api/project/rename", { name }); loadRail(); } catch (err) { tell(err); }
  }
}
$("projectRename").onkeydown = ev => { if (ev.key === "Enter") rename(true); if (ev.key === "Escape") rename(false); };
$("projectRename").onblur = () => rename(true);

// Hosted, each person has a wallet of cycles that requests are paid from (credits.py): the pill shows what is
// free to spend, the bar how much of one request's limit that covers. Click it for the wallet.
const fmt = n => Math.round(n || 0).toLocaleString();
const day = t => new Date(t * 1000).toLocaleDateString([], { day: "numeric", month: "short", year: "numeric" });
const sizeOf = n => n < 100 ? "Sketch" : n < 500 ? "Program" : n < 1500 ? "Game" : "Epic";
const SPLIT = { writing: ["Writing", "var(--split-writing)"], testing: ["Testing on the Spectrum", "var(--split-testing)"],
                debugging: ["Debugging", "var(--split-debugging)"], assembling: ["Assembling", "var(--split-assembling)"],
                thinking: ["Thinking", "var(--faint)"] };
function splitText(spent) {
  const total = Object.values(spent || {}).reduce((a, b) => a + b, 0);
  return total ? "Where the cycles went: " + Object.entries(spent).sort((a, b) => b[1] - a[1])
    .map(([k, v]) => (SPLIT[k] || [k])[0].toLowerCase() + " " + Math.round(100 * v / total) + "%").join(", ") : "";
}
let wallet = null, meter = null;
function showBudget(budget) {
  wallet = budget;
  $("budget").hidden = !budget;
  if (!budget) return;
  const left = Math.max(0, budget.available);
  $("budgetLeft").textContent = fmt(left);
  $("budgetBar").style.width = Math.min(100, 100 * left / Math.max(budget.limit, 1)) + "%";
  $("budget").className = "budget" + (left < 1 ? " out" : left < budget.limit / 5 ? " low" : "");
  $("topup").hidden = left >= 1;
  if (!$("walletSheet").hidden) drawWallet(budget, null);
}
function drawWallet(w, history) {
  $("walletBig").replaceChildren(fmt(w.available), el("small", "", "cycles to spend"));
  const facts = [];
  if (w.held) facts.push(fmt(w.held) + " held by requests at work");
  facts.push((w.plan_cycles ? fmt(w.plan_cycles) + " from your plan  ·  " : "") + fmt(w.bought) + " bought (never run out)  ·  " + fmt(w.free) + " free");
  if (w.expiring) facts.push(fmt(w.expiring.cycles) + " free cycles go " + new Date(w.expiring.at * 1000)
    .toLocaleString([], { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" }));
  facts.push((w.weekly ? w.weekly + " free cycles every week until " + day(w.free_until) + " (unused ones don't carry over)" + "  ·  " : "") +
             "a request pauses and asks at " + fmt(w.limit));
  $("walletFacts").replaceChildren(...facts.map(f => el("div", "", f)));
  drawPlans(w);
  $("packs").previousElementSibling.textContent = w.buy === false
    ? "Cycles are not on sale yet. Ask the workbench's admin if you need more."
    : "Add a cassette of cycles. Bought cycles never run out.";
  $("packs").hidden = w.buy === false;
  if (!$("packs").childElementCount && w.buy !== false) {
    for (const pack of w.packs) {
      const b = el("button", "pack");
      b.append(el("b", "", pack.label + "  ·  \u00a3" + pack.price), el("span", "", fmt(pack.cycles) + " cycles"), el("small", "", pack.note));
      b.onclick = async () => {
        try {
          b.disabled = true;
          const reply = await post("/api/topup", { pack: pack.id });
          if (reply.url) { location.href = reply.url; return; }      // Stripe's payment page; it sends us back to ?paid=
          showBudget(reply.budget); openWallet();
        } catch (err) { tell(err); } finally { b.disabled = false; }
      };
      $("packs").append(b);
    }
  }
  if (!history) return;
  const words = { welcome: "Welcome", comeback: "Welcome back", weekly: "This week's free cycles", daily: "Free cycles for the day", pack: "Bought", reward: "Reward", admin: "From the workbench",
                  carried: "Carried over" };
  const takenBack = { refunded: "Taken back: payment refunded", disputed: "Taken back: payment disputed" };
  $("ledger").replaceChildren(...history.filter(e => e.kind !== "opened").slice(0, 30).map(e => {
    const row = el("div"), what = el("span");
    const plus = e.kind === "grant" || e.kind === "refund";
    what.append(e.kind === "charge" ? (e.request || "A request") : e.kind === "refund" ? "Refund: " + (e.why || "")
                : e.kind === "revoke" ? takenBack[e.why] || "Taken back"
                : e.note || words[e.source] || "Cycles", el("small", "", new Date(e.at).toLocaleString([], { dateStyle: "short", timeStyle: "short" })));
    row.append(what, el("span", plus ? "plus" : "minus", (plus ? "+" : "−") + fmt(e.cycles)));
    return row;
  }));
}
// Plans (credits.PLANS): a monthly allowance for a monthly or yearly fee. Picking one goes to Stripe's payment page
// (or, for someone who pays for one already, to its billing page, where plans are changed and cancelled).
let billing = "monthly";
function drawPlans(w) {
  const mine = w.plan || { plan: "ZX81" };
  $("planBox").hidden = !w.plans || (w.buy === false && mine.plan === "ZX81");
  if ($("planBox").hidden) return;
  const spec = w.plans.find(p => p.id === mine.plan) || w.plans[0];
  $("planSay").textContent = mine.plan === "ZX81"
    ? "Or take a plan: cycles every month, more than the same money buys in cassettes, and bigger requests."
    : "Your plan: " + spec.label + ", " + fmt(spec.cycles) + " cycles a month" +
      (mine.past_due ? ". The last payment did not go through: update your card."
       : mine.ends ? ", ends " + day(mine.ends) : mine.renews ? ", renews " + day(mine.renews) : "") +
      (mine.gift ? " (given by the workbench)" : "") + ".";
  $("planManage").hidden = !mine.manage;
  for (const b of $("billing").children) b.className = b.dataset.b === billing ? "on" : "";
  $("plans").replaceChildren(...w.plans.map(p => {
    const b = el("button", "plan" + (p.id === mine.plan ? " mine" : ""));
    const price = p.monthly === 0 ? "Free" : billing === "annual" ? "\u00a3" + p.annual + " a year" : "\u00a3" + p.monthly + " a month";
    b.append(el("b", "", p.label), el("span", "", price),
             el("span", "", p.cycles ? fmt(p.cycles) + " cycles a month" : "free cycles to start"),
             el("small", "", p.note + (p.limit > 500 ? " · requests up to " + fmt(p.limit) : "") +
                             (p.desks > 1 ? " · " + p.desks + " projects at once" : "")));
    if (p.id === mine.plan) b.append(el("span", "tag", "Yours"));
    else if (p.popular) b.append(el("span", "tag", "Popular"));
    b.disabled = p.id === "ZX81" || p.id === mine.plan || w.buy === false;
    b.onclick = async () => {
      try {
        b.disabled = true;
        const reply = await post("/api/plan", { plan: p.id, billing });
        if (reply.url) { location.href = reply.url; return; }      // Stripe's payment page or billing portal
        showBudget(reply.budget); openWallet();
      } catch (err) { tell(err); } finally { b.disabled = false; }
    };
    return b;
  }));
}
for (const b of $("billing").children) b.onclick = () => { billing = b.dataset.b; if (wallet) drawPlans(wallet); };
$("planManage").onclick = async () => {
  try {
    const reply = await post("/api/plan/manage", {});
    location.href = reply.url;
  } catch (err) { tell(err); }
};
async function openWallet() {
  try {
    const data = await (await fetch("/api/wallet")).json();
    if (!data.wallet) return;
    drawWallet(data.wallet, data.history);
    $("walletSheet").hidden = false;
  } catch (err) { tell(err); }
}
$("budget").onclick = ev => { ev.stopPropagation(); openWallet(); };
$("closeWallet").onclick = () => { $("walletSheet").hidden = true; };
$("walletSheet").onclick = ev => { if (ev.target === $("walletSheet")) $("walletSheet").hidden = true; };
document.addEventListener("click", () => { $("avatarMenu").hidden = true; $("seg").classList.remove("open"); });

// The avatar's menu: who you are, the admin page (administrators), projects and memory.
$("avatar").onclick = ev => {
  ev.stopPropagation();
  const menu = $("avatarMenu"), r = $("avatar").getBoundingClientRect();
  menu.hidden = !menu.hidden;
  menu.style.left = (r.right + 8) + "px"; menu.style.top = "auto"; menu.style.bottom = (innerHeight - r.bottom) + "px";
  if (innerWidth <= 900) { menu.style.left = "auto"; menu.style.right = "8px"; menu.style.bottom = "auto"; menu.style.top = (r.bottom + 8) + "px"; }
};
addEventListener("resize", () => { $("avatarMenu").hidden = true; });
$("menuProjects").onclick = () => { setNarrow(false); $("projectFilter").focus(); };
$("menuMemory").onclick = () => $("memoryBtn").click();

// -- the composer --------------------------------------------------------------------------------
// A picture to send with the request. It is shrunk here first: the agent needs no more than
// about 1500 pixels a side, and a phone photo is several times that.
let attachment = null;
$("attach").onclick = () => $("pick").click();
$("pick").onchange = async () => {
  const file = $("pick").files[0];
  $("pick").value = "";
  if (!file) return;
  try {
    const picture = await createImageBitmap(file);
    const scale = Math.min(1, 1568 / Math.max(picture.width, picture.height));
    const canvas = el("canvas");
    canvas.width = Math.round(picture.width * scale); canvas.height = Math.round(picture.height * scale);
    const pen = canvas.getContext("2d");
    pen.fillStyle = "#fff"; pen.fillRect(0, 0, canvas.width, canvas.height);
    pen.drawImage(picture, 0, 0, canvas.width, canvas.height);
    const url = canvas.toDataURL("image/jpeg", 0.88);
    attachment = { type: "image/jpeg", data: url.slice(url.indexOf(",") + 1) };
    $("attachedImg").src = url; $("attached").hidden = false;
    input.placeholder = "Anything to add about the picture? (optional)";
  } catch (err) { notice("That file could not be read as a picture."); }
};
function unattach() {
  attachment = null; $("attached").hidden = true;
  input.placeholder = running ? QUEUE_PLACEHOLDER : PLACEHOLDER;
}
$("unattach").onclick = unattach;

async function send() {
  const text = input.value.trim();
  if (!text && !attachment) return;
  const body = attachment ? { text, image: attachment, kind: $("kind").value } : { text };
  input.value = ""; input.style.height = ""; $("estimate").textContent = "";
  try { if (asleep) await awake(); await post("/api/message", body); running = true; unattach(); }
  catch (err) { input.value = text; notice(err.message); }
}
$("form").onsubmit = ev => { ev.preventDefault(); send(); };
input.onkeydown = ev => { if (ev.key === "Enter" && !ev.shiftKey) { ev.preventDefault(); send(); } };
// Before sending: roughly what a request like this uses (the bands are in credits.BANDS).
const BANDS = { tweak: [5, 60], fix: [30, 200], feature: [90, 320], program: [300, 1200], picture: [150, 700] };
function estimate() {
  const text = input.value.toLowerCase();
  if (!text.trim() && !attachment) { $("estimate").textContent = ""; return; }
  const kind = attachment ? "picture"
    : /\b(fix|bug|broken|crash|error|wrong|doesn'?t|won'?t|isn'?t)\b/.test(text) ? "fix"
    : /\b(colou?r|faster|slower|rename|change|tweak|move|bigger|smaller|text|word)\b/.test(text) && text.length < 120 ? "tweak"
    : !shownFiles.length || /\b(write|make|build|create) (a|an|me)\b|\bnew (game|program)\b/.test(text) ? "program" : "feature";
  const [lo, hi] = BANDS[kind];
  $("estimate").textContent = "about " + lo + "–" + fmt(hi) + " cycles";
}
input.oninput = () => { input.style.height = ""; input.style.height = Math.min(input.scrollHeight, 160) + "px"; estimate(); };
$("stop").onclick = () => post("/api/stop").catch(tell);

// -- the sheets ----------------------------------------------------------------------------------
// Projects: each has its own chat, programs and place in the library.
$("reset").onclick = () => post("/api/project/new").catch(tell);
// History: a version of the programs is kept after each request and each save by hand. Picking one
// shows its files, with the lines that differ from the current file marked; it can be put back.
function lineDiff(old, now) {
  const a = old.split("\n"), b = now.split("\n");
  if (a.length * b.length > 4e6) return a.map(text => ({ text, kind: "" }));   // too big to compare: just show it
  const best = Array.from({ length: a.length + 1 }, () => new Uint32Array(b.length + 1));
  for (let i = a.length - 1; i >= 0; i--)
    for (let j = b.length - 1; j >= 0; j--)
      best[i][j] = a[i] === b[j] ? best[i + 1][j + 1] + 1 : Math.max(best[i + 1][j], best[i][j + 1]);
  const out = [];
  let i = 0, j = 0;
  while (i < a.length || j < b.length) {
    if (i < a.length && j < b.length && a[i] === b[j]) { out.push({ text: a[i], kind: "" }); i++; j++; }
    else if (j < b.length && (i === a.length || best[i][j + 1] >= best[i + 1][j])) out.push({ text: b[j++], kind: "del" });
    else out.push({ text: a[i++], kind: "add" });
  }
  return out;
}
async function showVersion(version, name) {
  const tabs = $("versionTabs");
  tabs.replaceChildren();
  for (const f of version.files) {
    const b = el("button", f === name ? "on" : "", f);
    b.onclick = () => showVersion(version, f);
    tabs.append(b);
  }
  for (const b of $("versions").children) b.classList.toggle("on", b.dataset.n === String(version.n));
  const [then, now] = await Promise.all([
    fetch(`/api/history/file?n=${version.n}&name=${encodeURIComponent(name)}`).then(r => r.ok ? r.text() : ""),
    fetch("/api/file?name=" + encodeURIComponent(name)).then(r => r.ok ? r.text() : null),
  ]);
  const pre = $("versionText");
  pre.replaceChildren();
  const shown = now === null ? then.split("\n").map(text => ({ text, kind: "" })) : lineDiff(then, now);
  for (const line of shown) pre.append(line.kind ? el("span", line.kind, line.text || " ") : line.text + "\n");
  const changed = shown.filter(l => l.kind).length;
  $("versionNote").textContent = now === null ? name + " is not in the project now"
    : changed ? "Green: in this version.  Red: in the program now." : "Same as the program now.";
  $("restore").hidden = false;
  $("restore").onclick = async () => {
    try {
      const data = await post("/api/history/restore", { n: version.n });
      $("historySheet").hidden = true; fileStamp = {}; filesDirty = true;
      notice(data.changed.length ? "Went back to version " + version.n + ": " + data.changed.join(", ")
                                 : "Nothing to change: that is the current version.");
    } catch (err) { tell(err); }
  };
}
$("historyBtn").onclick = async () => {
  try {
    const { versions } = await (await fetch("/api/history")).json();
    const list = $("versions");
    list.replaceChildren();
    $("versionTabs").replaceChildren(); $("versionText").textContent = ""; $("restore").hidden = true;
    $("versionNote").textContent = versions.length ? "Pick a version." : "No versions yet: one is kept after each request and each save.";
    for (const v of versions) {
      const b = el("button");
      b.dataset.n = v.n;
      b.append("Version " + v.n + "  ·  " + new Date(v.at * 1000).toLocaleString([], { dateStyle: "short", timeStyle: "short" }) +
               (v.cycles != null ? "  ·  " + fmt(v.cycles) + " cycles" : ""), el("small", "", v.why));
      b.onclick = () => showVersion(v, v.files.includes(currentFile) ? currentFile : v.files[0]);
      list.append(b);
    }
    $("historySheet").hidden = false;
  } catch (err) { tell(err); }
};
$("closeHistory").onclick = () => { $("historySheet").hidden = true; };
$("historySheet").onclick = ev => { if (ev.target === $("historySheet")) $("historySheet").hidden = true; };

// Sharing: a page anyone can open to play the program as it was last run, in an emulator in their browser.
let shareLink = null;   // the path of this project's link, from the updates; null when not shared
function showShare() {
  const shared = !!shareLink;
  $("shareText").textContent = shared
    ? "Anyone with this link can play the program, without signing in. Update it after you change the program; stop sharing to take it down."
    : "Make a link that anyone can open to play this program in their web browser, without signing in. It shares the program as it was last run, with its source. You can take it down at any time.";
  $("shareLinkRow").hidden = !shared;
  if (shared) { $("shareLink").href = location.origin + shareLink; $("shareLink").textContent = location.origin + shareLink; }
  $("shareStop").hidden = !shared;
  $("shareGo").textContent = shared ? "Update to the last run" : "Make the link";
}
$("shareBtn").onclick = () => { showShare(); $("shareSheet").hidden = false; };
$("shareGo").onclick = async () => {
  try { shareLink = (await post("/api/share")).link; $("shareLive").hidden = false; showShare(); } catch (err) { tell(err); }
};
$("shareStop").onclick = async () => {
  try { await post("/api/share/stop"); shareLink = null; $("shareLive").hidden = true; showShare(); } catch (err) { tell(err); }
};
$("shareCopy").onclick = () => navigator.clipboard.writeText($("shareLink").href).then(() => notice("Link copied."), tell);
$("closeShare").onclick = () => { $("shareSheet").hidden = true; };
$("shareSheet").onclick = ev => { if (ev.target === $("shareSheet")) $("shareSheet").hidden = true; };

// Memory: the notes the agent keeps about this person; any can be removed.
function showNotes(notes) {
  const box = $("notes");
  box.replaceChildren(el("p", "", notes.length
    ? "The agent keeps these notes itself and sees them at the start of every conversation, in all your projects."
    : "Nothing yet. The agent notes things worth knowing next time, such as your preferences, and they will show here."));
  notes.forEach((note, i) => {
    const row = el("div", "note");
    const b = el("button", "", "Forget");
    b.onclick = () => post("/api/memory/forget", { number: i + 1 }).then(data => showNotes(data.notes), tell);
    row.append(el("span", "", note.text),
      el("small", "", new Date(note.at * 1000).toLocaleDateString([], { dateStyle: "medium" })), b);
    box.append(row);
  });
}
$("memoryBtn").onclick = async () => {
  try { showNotes((await (await fetch("/api/memory")).json()).notes); $("memory").hidden = false; }
  catch (err) { tell(err); }
};
$("closeMemory").onclick = () => { $("memory").hidden = true; };
$("memory").onclick = ev => { if (ev.target === $("memory")) $("memory").hidden = true; };

// -- the Spectrum ---------------------------------------------------------------------------------
// The emulator's screen and sound each arrive as one long response made of frames: a 4-byte
// length, then that many bytes (an empty frame now and then shows the connection is alive).
// Reads frames until the response ends or wanted() says stop. Takes an address or a response.
async function readFrames(source, onFrame, wanted) {
  const r = typeof source === "string" ? await fetch(source) : source;
  if (!r.ok) throw new Error("no stream");
  const reader = r.body.getReader();
  let held = new Uint8Array(0);
  for (;;) {
    const { done, value } = await reader.read();
    if (done) return;
    const joined = new Uint8Array(held.length + value.length);
    joined.set(held); joined.set(value, held.length); held = joined;
    while (held.length >= 4) {
      const size = new DataView(held.buffer, held.byteOffset).getUint32(0);
      if (held.length < 4 + size) break;
      if (size) onFrame(held.slice(4, 4 + size));
      held = held.slice(4 + size);
    }
    if (!wanted()) { reader.cancel(); return; }
  }
}
const pause = ms => new Promise(done => setTimeout(done, ms));

const seen = { frames: 0, bytes: 0 };   // for the stats read-out
function showFrame(png) {
  const tv = $("tv"), old = tv.src;
  tv.src = URL.createObjectURL(new Blob([png], { type: "image/png" }));
  if (viewingRun === null) { tv.hidden = false; $("tvOff").hidden = true; }
  seen.frames += 1; seen.bytes += png.length;
  if (old) setTimeout(() => URL.revokeObjectURL(old), 1000);
}

async function screen() {
  for (;;) {
    try {
      if (!document.hidden && !asleep) await readFrames("/api/screen.stream", showFrame, () => !document.hidden);
    } catch (err) { /* server gone; follow() says so */ }
    await pause(1500);
  }
}

// Sound: the first frame says what the samples are, the rest are the samples; silence is not sent.
// Each piece is queued to play straight after the one before, a little behind real time.
let sound = null;
$("soundBtn").onclick = async ev => {
  ev.stopPropagation();
  if (sound) { sound.close(); sound = null; $("soundBtn").classList.remove("on"); return; }
  const audio = sound = new AudioContext();
  $("soundBtn").classList.add("on");
  while (sound === audio) {
    let format = null, due = 0;
    try {
      await readFrames("/api/sound.stream", frame => {
        if (!format) { format = JSON.parse(new TextDecoder().decode(frame)); return; }
        const samples = new Int16Array(frame.buffer, frame.byteOffset, frame.length >> 1);
        const count = samples.length / format.channels;
        const piece = audio.createBuffer(format.channels, count, format.rate);
        for (let c = 0; c < format.channels; c++) {
          const out = piece.getChannelData(c);
          for (let i = 0; i < count; i++) out[i] = samples[i * format.channels + c] / 32768;
        }
        const source = audio.createBufferSource();
        source.buffer = piece; source.connect(audio.destination);
        const now = audio.currentTime;
        if (due < now + 0.03 || due > now + 0.6) due = now + 0.12;   // starting, or drifted: settle again
        source.start(due); due += piece.duration;
        seen.bytes += frame.length;
      }, () => sound === audio && !document.hidden);
    } catch (err) { /* try again */ }
    await pause(1000);
  }
};

$("resetBtn").onclick = () => post("/api/reset").catch(tell);
$("viewBtn").onclick = ev => { ev.stopPropagation(); $("seg").classList.toggle("open"); };

// Typing on the Spectrum: click its screen (or Keyboard), then keys go to the emulator until you click away.
const KEYS = { " ": ["SPACE"], Enter: ["ENTER"], Shift: ["CAPS_SHIFT"], Control: ["SYMBOL_SHIFT"], Escape: ["CAPS_SHIFT", "SPACE"],
  Backspace: ["CAPS_SHIFT", "0"], ArrowLeft: ["CAPS_SHIFT", "5"], ArrowDown: ["CAPS_SHIFT", "6"], ArrowUp: ["CAPS_SHIFT", "7"],
  ArrowRight: ["CAPS_SHIFT", "8"] };
const HINT = "Click to type on the Spectrum", HINT_ON = "Typing goes to the Spectrum  ·  Shift = CAPS SHIFT, Ctrl = SYMBOL SHIFT, Esc = BREAK  ·  click elsewhere to stop";
const held = new Map();
let keyLine = Promise.resolve();        // one at a time, so a key never comes up before it went down
function sendKeys(keys, down) {
  keyLine = keyLine.then(() => post("/api/keys", { keys, down })).catch(() => {});
}
$("keysBtn").onclick = ev => { ev.stopPropagation(); if (document.activeElement === $("tvBox")) $("tvBox").blur(); else $("tvBox").focus(); };
$("keysBtn").onmousedown = ev => ev.preventDefault();   // keep the screen's focus when switching it off
$("tvBox").onkeydown = ev => {
  if (ev.altKey || ev.metaKey) return;
  const keys = KEYS[ev.key] || (/^[a-z0-9]$/i.test(ev.key) ? [ev.key.toUpperCase()] : null);
  if (!keys) return;
  ev.preventDefault();
  if (held.has(ev.code)) return;        // the keyboard's own repeat
  held.set(ev.code, keys); sendKeys(keys, true); drawKeys();
};
$("tvBox").onkeyup = ev => {
  const keys = held.get(ev.code);
  if (keys) { held.delete(ev.code); sendKeys(keys, false); ev.preventDefault(); drawKeys(); }
};
$("tvBox").onfocus = () => { $("keyHint").textContent = HINT_ON; $("keysBtn").classList.add("on"); drawKeys(); };
$("tvBox").onblur = () => {
  $("keyHint").textContent = HINT; $("keysBtn").classList.remove("on");
  for (const keys of held.values()) sendKeys(keys, false);
  held.clear(); drawKeys();
};

// Stats: what the page measures itself (frames, data, round trip) and what the server reports.
let statsTimer = null;
$("statsBtn").onclick = ev => {
  ev.stopPropagation();
  const on = !statsTimer;
  $("stats").hidden = !on; $("statsBtn").classList.toggle("on", on);
  if (!on) { clearInterval(statsTimer); statsTimer = null; return; }
  let last = { ...seen, at: performance.now() };
  const show = async () => {
    const asked = performance.now();
    let server = {};
    try { server = await (await fetch("/api/stats")).json(); } catch (err) {}
    const now = performance.now(), took = (now - last.at) / 1000;
    const out = [
      "screen     " + ((seen.frames - last.frames) / took).toFixed(1) + " frames/s",
      "data       " + ((seen.bytes - last.bytes) / took / 1024).toFixed(1) + " KB/s",
      "round trip " + Math.round(now - asked) + " ms",
    ];
    if (server.memory_total_mb) out.push(
      "memory     " + server.memory_used_mb + " of " + server.memory_total_mb + " MB",
      "load       " + server.load.toFixed(2) + " on " + server.cores + " cores");
    if (server.emulator_mb) out.push("emulator   " + (server.emulator_cpu ?? "?") + "% cpu, " + server.emulator_mb + " MB");
    if (server.sessions) out.push("people     " + server.sessions + " here, " + server.working + " working");
    $("stats").textContent = out.join("\n");
    last = { ...seen, at: now };
  };
  show(); statsTimer = setInterval(show, 2000);
};

// -- the program ------------------------------------------------------------------------------------
// The listing: Sinclair BASIC and Z80 assembly coloured; a mark beside each line changed since the last run
// (green: new, amber: changed); the line a report names (2 Variable not found, 30:1) shaded, with that
// statement underlined. Hovering a PRINT AT or PLOT line outlines where it draws on the screen; clicking a
// label in assembly offers to debug from there.
const BASIC_WORDS = new Set(("BEEP BORDER BRIGHT CAT CIRCLE CLEAR CLOSE CLS CONTINUE COPY DATA DEF DIM DRAW ERASE FLASH FN " +
  "FOR FORMAT GO SUB TO IF THEN INK INPUT INVERSE LET LINE LIST LLIST LOAD LPRINT MERGE MOVE NEW NEXT OPEN OUT OVER " +
  "PAPER PAUSE PLAY PLOT POKE PRINT RANDOMIZE READ REM RESTORE RETURN RUN SAVE SPECTRUM STEP STOP VERIFY AT TAB AND OR " +
  "NOT USR VAL VAL$ LEN CODE CHR$ STR$ INKEY$ PEEK IN ABS SGN INT SQR SIN COS TAN ASN ACS ATN LN EXP RND PI SCREEN$ " +
  "ATTR POINT BIN").split(" "));
const ASM_DIRECTIVES = new Set(("org equ db dw dd ds defb defw defd defs defm dz dm block include incbin device savesna " +
  "savetap savebin output end align macro endm if else endif ifdef ifndef dup edup rept endr struct ends module " +
  "endmodule assert display opt").split(" "));
//                  string          keyword     variable            number                                 :    the rest
const BASIC_TOKEN = /("[^"]*"?)|([A-Z]+\$?)|([a-z][a-z0-9]*\$?)|(\d+\.?\d*(?:[eE][+-]?\d+)?|\.\d+)|(:)|([^"A-Za-z\d:.]+|.)/g;
const ASM_TOKEN = /("[^"]*"?|'[^']*'?)|(;.*)|(\$[0-9a-fA-F]+|#[0-9a-fA-F]+|0x[0-9a-fA-F]+|%[01]+|\b\d[0-9a-fA-F]*[hH]?\b)|([A-Za-z_.@][\w.@]*:?)|(\s+|.)/g;
let runBase = {};      // each source file's text when the last run started: the marks are against it
let errorAt = null;    // the line the last failed run's report names: {file, line, stmt}
let jumpLine = null;   // a line to bring into view when the listing is next drawn

function basicBody(text, errStmt) {
  const parts = [];
  let n = 1, part = el("span", errStmt === 1 ? "stmt" : ""), into = part;
  parts.push(part);
  for (const m of text.matchAll(BASIC_TOKEN)) {
    const [t, str, word, , num, colon] = m;
    if (into !== part) { into.append(t); continue; }       // after REM the rest of the line is the comment
    if (str) into.append(el("span", "str", str));
    else if (word && BASIC_WORDS.has(word)) {
      if (word === "REM") { into = el("span", "rem", word); part.append(into); }
      else into.append(el("span", "kw", word));
    } else if (num) into.append(el("span", "n", num));
    else if (colon) {
      part.append(":"); n += 1;
      part = into = el("span", errStmt === n ? "stmt" : ""); parts.push(part);
    } else into.append(t);
  }
  return parts;
}
function asmBody(line) {
  const out = [];
  let first = true;
  for (const m of line.matchAll(ASM_TOKEN)) {
    const [t, str, comment, num, word] = m;
    if (str) out.push(el("span", "str", t));
    else if (comment) out.push(el("span", "rem", t));
    else if (num) out.push(el("span", "n", t));
    else if (word && m.index === 0) out.push(el("span", "lbl", t));          // column 0: a label
    else if (word && first) {                                                 // the instruction or directive
      first = false;
      out.push(el("span", ASM_DIRECTIVES.has(t.toLowerCase().replace(/^\./, "")) ? "dir" : "kw", t));
    } else out.push(t);
  }
  return out;
}
// For each line of the program now: "" (as it was), "added" or "edited" since `old`.
function changedLines(old, now, basic) {
  if (basic) {
    const before = new Map(), plain = new Set();
    for (const line of old.split(/\r?\n/)) { const m = /^\s*(\d+)\s/.exec(line); m ? before.set(m[1], line) : plain.add(line); }
    return now.map(line => {
      const m = /^\s*(\d+)\s/.exec(line);
      if (!m) return plain.has(line) || !line.trim() ? "" : "added";
      return !before.has(m[1]) ? "added" : before.get(m[1]) !== line ? "edited" : "";
    });
  }
  const diff = lineDiff(old.replace(/\n$/, ""), now.join("\n")), marks = [];
  diff.forEach((d, i) => {                    // lineDiff: "del" is only in the program now, "add" only in the old one
    if (d.kind === "") marks.push("");
    else if (d.kind === "del") marks.push((diff[i - 1] || {}).kind === "add" || (diff[i + 1] || {}).kind === "add" ? "edited" : "added");
  });
  return marks;
}
function highlight(text, name) {
  const pre = $("source");
  pre.replaceChildren();
  const basic = /\.bas$/i.test(name), lines = text.replace(/\n$/, "").split(/\r?\n/);
  const marks = runBase[name] !== undefined && runBase[name] !== text ? changedLines(runBase[name], lines, basic) : [];
  let changed = 0;
  lines.forEach((line, i) => {
    const row = el("span", "ln");
    if (marks[i]) { row.classList.add(marks[i]); row.title = marks[i] === "added" ? "New since the last run" : "Changed since the last run"; changed++; }
    if (basic) {
      const m = /^\s*(\d+)\s?(.*)$/.exec(line);
      if (line.trimStart().startsWith("#")) row.append(el("span", "num", ""), el("span", "rem", line));
      else if (m) {
        const err = errorAt && errorAt.file === name && errorAt.line === +m[1];
        row.dataset.line = m[1];
        if (err) { row.classList.add("err"); row.title = "The last run stopped here, at statement " + errorAt.stmt; }
        row.append(el("span", "num", m[1]), ...basicBody(m[2], err ? errorAt.stmt : 0));
        row.onmouseenter = () => showCells(m[2]);
        row.onmouseleave = hideCells;
      } else row.append(el("span", "num", ""), line);
    } else {
      row.classList.add("plain");
      row.append(...asmBody(line));
      if (!line.trim()) row.append(" ");
      const label = /^([A-Za-z_.@][\w.@]*)/.exec(line);
      if (label && /\.asm$/i.test(name) && !/^\s*(equ|=)/i.test(line.slice(label[0].length).replace(/^:/, ""))) {
        const tag = row.querySelector(".lbl");
        tag.style.cursor = "pointer";
        tag.title = "Ask the agent to debug from " + label[1];
        tag.onclick = () => {
          input.value = `Debug ${name} with a breakpoint at ${label[1]}: run it, stop there, show me the registers and say what you find.`;
          input.focus(); input.oninput();
        };
      }
    }
    pre.append(row);
  });
  if (!editing && $("fileNote").textContent !== "running…")
    $("fileNote").textContent = changed ? changed + (changed === 1 ? " line" : " lines") + " changed since the last run" : "";
  if (jumpLine !== null) {
    const row = pre.querySelector(`[data-line="${jumpLine}"]`);
    jumpLine = null;
    if (row) flashRow(row);
  }
}
function flashRow(row) {
  row.scrollIntoView({ block: "center" });
  row.classList.remove("flash"); void row.offsetWidth; row.classList.add("flash");
}
// A report's place: "2 Variable not found, 30:1" is line 30, statement 1.
function placeOf(report) {
  const m = /,\s*(\d+):(\d+)\s*$/.exec(report || "");
  return m ? { line: +m[1], stmt: +m[2] } : null;
}
function noteReport(report, ok, file) {
  const place = /\.bas$/i.test(file || "") ? placeOf(report) : null;
  errorAt = !ok && place ? { file, ...place } : null;
  fileStamp = {}; filesDirty = true;           // draw the listing again with it
  if (!replaying) files();
}
function jumpTo(line) {
  const program = shownFiles.find(f => f.source && /\.bas$/i.test(f.name));
  if (editing) return notice("Save or cancel your changes first.");
  jumpLine = line;
  if (program && currentFile !== program.name) { currentFile = program.name; pinned = true; }
  const row = currentFile === (program || {}).name && $("source").querySelector(`[data-line="${line}"]`);
  if (row) { jumpLine = null; flashRow(row); } else { fileStamp = {}; files(); }
}
// Before a run: remember every source as it is, so the listing can mark what changes after it.
async function snapshotSources() {
  const names = shownFiles.filter(f => f.source).map(f => f.name);
  const texts = await Promise.all(names.map(n => fetch("/api/file?name=" + encodeURIComponent(n)).then(r => r.ok ? r.text() : null).catch(() => null)));
  names.forEach((n, i) => { if (texts[i] !== null) runBase[n] = texts[i]; });
  fileStamp = {}; files();
}
// Where a PRINT AT or PLOT line draws: an outline over those character cells of the live screen.
function showCells(body) {
  const img = $("runFrame").hidden ? $("tv") : $("runFrame");          // the picture on show
  if (img.hidden || !img.naturalWidth || Math.abs(img.naturalWidth / img.naturalHeight - 4 / 3) > 0.02) return;   // a 320 x 240 screen with its border
  let r, c, w = 1;
  const at = /\bPRINT\b[^:]*?\bAT\s+(\d+)\s*,\s*(\d+)\s*;\s*("([^"]*))?/.exec(body);
  const plot = /\bPLOT\s+(?:[A-Z]+\s+\d+\s*;\s*)*(\d+)\s*,\s*(\d+)/.exec(body);
  if (at) { r = +at[1]; c = +at[2]; if (at[3]) w = Math.max(1, at[4].length); }
  else if (plot) { c = Math.floor(+plot[1] / 8); r = Math.floor((175 - +plot[2]) / 8); }
  else return;
  if (r < 0 || r > 23 || c > 31) return;
  w = Math.min(w, 32 - c);
  const box = $("tvBox").getBoundingClientRect(), frame = img.getBoundingClientRect();
  const scale = Math.min(frame.width / img.naturalWidth, frame.height / img.naturalHeight);
  const dw = img.naturalWidth * scale, dh = img.naturalHeight * scale;
  const x0 = frame.left - box.left + (frame.width - dw) / 2 + dw * 0.1, y0 = frame.top - box.top + (frame.height - dh) / 2 + dh * 0.1;
  const cw = dw * 0.8 / 32, ch = dh * 0.8 / 24;
  Object.assign($("cellbox").style, { left: x0 + c * cw + "px", top: y0 + r * ch + "px", width: w * cw + "px", height: ch + "px" });
  $("cellbox").hidden = false;
}
function hideCells() { $("cellbox").hidden = true; }

// Writing a program yourself: the listing becomes an editor; saving stores it and runs it.
let editing = false, shownText = "";
function edit(on, text) {
  editing = on;
  $("editor").hidden = !on; $("source").hidden = on || !currentFile;
  $("saveFile").hidden = !on; $("runFile").hidden = on;
  $("editFile").textContent = on ? "Cancel" : "Edit";
  if (on) { $("programEmpty").hidden = true; $("editor").value = text; $("editor").focus(); }
  else { fileStamp = {}; filesDirty = true; files(); }
}
$("editFile").onclick = () => { if (editing) edit(false); else if (currentFile) edit(true, shownText); };
const askName = () => { $("newName").hidden = false; $("newName").value = ""; $("newName").focus(); };
$("newFile").onclick = askName;
$("newProgram").onclick = askName;
$("newName").onkeydown = ev => {
  if (ev.key === "Escape") $("newName").hidden = true;
  if (ev.key !== "Enter") return;
  const name = $("newName").value.trim();
  if (!/^[A-Za-z0-9_-]{1,40}\.(bas|asm|inc)$/.test(name)) return notice("Use letters, digits, - or _ and end the name .bas, .asm or .inc");
  $("newName").hidden = true;
  currentFile = name; pinned = true;
  edit(true, name.endsWith(".bas") ? "10 REM " + name.replace(/\.bas$/, "") + "\n20 PRINT \"hello\"\n" : "");
};
async function run(name) {
  await snapshotSources();
  $("fileNote").textContent = "running…";
  const data = await post("/api/run", { name });
  const report = (/^report: (.*)$/m.exec(data.screen || "") || [])[1];
  $("fileNote").textContent = "";
  if (report && !report.startsWith("(")) { showReport(report, reportOk(report)); noteReport(report, reportOk(report), name); }
}
$("saveFile").onclick = async () => {
  try {
    await post("/api/file", { name: currentFile, text: $("editor").value });
    edit(false);
    if (currentFile.endsWith(".bas")) await run(currentFile);
  } catch (err) { tell(err); }
};
$("runFile").onclick = () => { if (currentFile) run(currentFile).catch(err => { $("fileNote").textContent = ""; tell(err); }); };

async function files() {
  try {
    if (editing) return;                 // leave the editor alone; drawn again when it closes
    filesDirty = false;
    const list = shownFiles;
    const sources = list.filter(f => f.source);
    if (!sources.some(f => f.name === currentFile)) {      // the program first, then what goes with it
      currentFile = (sources.find(f => f.name.endsWith(".bas")) || sources[0] || {}).name || null;
    }
    const names = $("fileName");
    names.replaceChildren();
    if (sources.length > 1) {
      for (const f of [...sources].sort((a, b) => /\.bas$/i.test(b.name) - /\.bas$/i.test(a.name))) {   // the program first
        const b = el("button", f.name === currentFile ? "on" : "", f.name);
        b.onclick = () => { currentFile = f.name; pinned = true; fileStamp = {}; files(); };
        names.append(b);
      }
    } else names.textContent = currentFile || "";
    $("newFile").hidden = sources.some(f => f.name.endsWith(".bas"));   // one program per project
    const now = sources.find(f => f.name === currentFile);
    $("projectSub").textContent = (now ? now.name + " · " : "") + "128K";
    const stem = currentFile ? currentFile.replace(/\.[^.]+$/, "") : "";
    const tape = list.find(f => f.name === stem + ".tap");
    $("tapeLink").hidden = !tape;
    if (tape) { $("tapeLink").href = "/api/file?name=" + encodeURIComponent(tape.name); $("tapeLink").title = "Download " + tape.name; }
    $("programEmpty").hidden = !!sources.length;
    $("source").hidden = !now;
    $("editFile").disabled = $("runFile").disabled = $("historyBtn").disabled = !now;
    if (now && (fileStamp.name !== now.name || fileStamp.modified !== now.modified)) {
      const text = await (await fetch("/api/file?name=" + encodeURIComponent(now.name))).text();
      highlight(text, now.name); shownText = text;
      fileStamp = { name: now.name, modified: now.modified };
    }
  } catch (err) { filesDirty = true; /* try again with the next update */ }
}

// Hosted, every request needs a sign-in token. It is kept in a cookie so that images and
// downloads carry it too; on your own machine /api/config says there is no sign-in.
const plainFetch = window.fetch.bind(window);
const here = location.origin + "/";
let auth = null, renewing = null;
const b64 = bytes => btoa(String.fromCharCode(...new Uint8Array(bytes))).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
const saved = {
  get(key) { try { return localStorage.getItem(key); } catch (err) { return null; } },
  set(key, value) { try { value === null ? localStorage.removeItem(key) : localStorage.setItem(key, value); } catch (err) {} },
};

async function getToken(params) {
  const r = await plainFetch(`https://${auth.domain}/oauth2/token`, {
    method: "POST", headers: { "Content-Type": "application/x-www-form-urlencoded" },
    body: new URLSearchParams({ client_id: auth.client, ...params }),
  });
  if (!r.ok) throw new Error("sign-in failed");
  const tokens = await r.json();
  document.cookie = `${auth.cookie}=${tokens.id_token}; path=/; Secure; SameSite=Strict; max-age=${tokens.expires_in}`;
  if (tokens.refresh_token) saved.set("specdev_refresh", tokens.refresh_token);
}

async function toSignIn() {
  const verifier = b64(crypto.getRandomValues(new Uint8Array(32)));
  sessionStorage.setItem("specdev_verifier", verifier);
  const challenge = b64(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(verifier)));
  location.replace(`https://${auth.domain}/oauth2/authorize?` + new URLSearchParams({
    response_type: "code", client_id: auth.client, redirect_uri: here, scope: "openid email",
    code_challenge: challenge, code_challenge_method: "S256",
  }));
  await new Promise(() => {});  // the page is being left
}

async function renew() {
  const refresh = saved.get("specdev_refresh");
  if (refresh) {
    try { return await getToken({ grant_type: "refresh_token", refresh_token: refresh }); }
    catch (err) { saved.set("specdev_refresh", null); }
  }
  await toSignIn();
}

window.fetch = async (...args) => {
  let r = await plainFetch(...args);
  if (r.status === 401 && auth) {
    renewing = renewing || renew().finally(() => { renewing = null; });
    await renewing;
    r = await plainFetch(...args);
  }
  return r;
};

// Hosted, the machine behind the page switches itself off when nobody is using it.
// /wake says whether it is up and starts it if not; wait here until it answers.
let waking = null, asleep = false;
function awake() {
  waking = waking || (async () => {
    for (;;) {
      try {
        const r = await fetch("/wake");
        if (r.ok && (await r.json()).state === "running" && (await plainFetch("/api/files")).status < 500) return;
      } catch (err) { /* try again */ }
      $("status").className = "pill working";
      $("statusText").textContent = "Starting the workbench, about a minute";
      await new Promise(done => setTimeout(done, 3000));
    }
  })().finally(() => { waking = null; });
  return waking;
}

// The dividers: drag to share the room between the panes; the choice is remembered on this device.
function divider(bar, name, box, across) {
  const root = document.documentElement.style;
  const kept = saved.get("specdev_size_" + name);
  if (kept) root.setProperty("--" + name, kept);
  bar.onpointerdown = down => {
    bar.setPointerCapture(down.pointerId);
    bar.classList.add("dragging"); document.body.classList.add("resizing");
    bar.onpointermove = move => {
      const r = box.getBoundingClientRect();
      const share = across ? (move.clientX - r.left) / r.width : (move.clientY - r.top) / r.height;
      const value = (Math.min(0.85, Math.max(0.15, share)) * 100).toFixed(1) + "%";
      root.setProperty("--" + name, value);
      saved.set("specdev_size_" + name, value);
    };
    bar.onpointerup = bar.onpointercancel = () => {
      bar.onpointermove = null;
      bar.classList.remove("dragging"); document.body.classList.remove("resizing");
    };
  };
  bar.ondblclick = () => { root.removeProperty("--" + name); saved.set("specdev_size_" + name, null); };
}
divider($("splitChat"), "chat", document.querySelector(".content"), true);
divider($("splitTv"), "tv", document.querySelector(".right"), false);

// -- the mission: where the request has got to --------------------------------------------------------
// A bar of phases over the conversation (Brief, Write, Run, Look, Fix, Done), filling as the agent's steps
// arrive, with the time, cycles, runs and failed runs so far. It follows the person's latest message.
const PHASES = [["Brief", "var(--accent)"], ["Write", "var(--zx-green)"], ["Run", "var(--zx-green)"],
                ["Look", "var(--zx-cyan)"], ["Fix", "var(--zx-yellow)"], ["Done", "var(--good)"]];
let mission = null;
function missionStep(name) {
  if (!mission || mission.done) return;
  const phase = name === "Agent" ? "Brief"
    : ["Write", "Edit", "assemble"].includes(name) ? (mission.runs ? "Fix" : "Write")
    : ["run_program", "debug_program"].includes(name) ? "Run"
    : ["read_screen", "screenshot", "play_test", "press_keys", "type_text"].includes(name) ? "Look" : null;
  if (!phase) return;
  if (phase === "Run") mission.runs += 1;
  mission.reached.add(phase); mission.now = phase;
}
const clock = s => Math.floor(s / 60) + ":" + String(Math.floor(s % 60)).padStart(2, "0");
function drawMission() {
  $("mission").hidden = !mission;
  if (!mission) return;
  $("phases").replaceChildren(...PHASES.map(([name, colour]) => {
    const live = running && !mission.done && mission.now === name;
    const p = el("div", "phase" + (live ? " now" : mission.reached.has(name) ? " done" : ""));
    p.style.setProperty("--c", colour);
    p.append(el("i"), el("span", "", name));
    return p;
  }));
  const seconds = mission.done ? mission.seconds || 0 : Math.max(0, Date.now() / 1000 - mission.at);
  const cycles = mission.done ? mission.cycles : meter && meter.cycles;
  const facts = [["Elapsed", clock(seconds)]];
  if (cycles != null) facts.push(["Cycles", fmt(cycles) + (!mission.done && meter && meter.limit != null ? " of " + fmt(meter.limit) : "")]);
  facts.push(["Runs", String(mission.runs)]);
  const out = facts.map(([k, v]) => { const f = el("span", "", k + " "); f.append(el("b", "", v)); return f; });
  if (mission.errors) out.push(el("span", "bad", mission.errors + (mission.errors === 1 ? " failed run" : " failed runs")));
  $("missionMeta").replaceChildren(...out);
}

// Finished blocks of four or more steps fold to one line saying what they did; click it to open them.
function foldGroups() {
  for (const g of log.querySelectorAll(":scope > .steps:not(.foldable)")) if (g !== group) fold(g);
  drawMinimap();
}
function fold(g) {
  const rows = [...g.children].filter(n => n.step);
  if (rows.length < 4) return;
  const kinds = new Map();
  let bad = 0, first = Infinity, last = 0;
  for (const n of rows) {
    const s = n.step;
    const kind = s.name === "reads" ? "READS" : ["Write", "Edit", "assemble"].includes(s.name) ? s.d.label.split(" ")[0] : s.d.label;
    kinds.set(kind, (kinds.get(kind) || 0) + (s.name === "reads" ? s.count || 1 : 1));
    if (n.classList.contains("bad")) bad += 1;
    if (s.at) first = Math.min(first, s.at);
    if (s.doneAt) last = Math.max(last, s.doneAt);
  }
  const what = [...kinds].sort((a, b) => b[1] - a[1]).slice(0, 3).map(([k, n]) => n > 1 ? k + " ×" + n : k).join(" · ");
  const sum = el("div", "step sum"), row = el("button", "row"), bar = el("i", "bar");
  bar.style.background = bad ? BAR.red : BAR.grey;
  row.append(bar, el("span", "lbl", rows.length + " steps"),
    el("span", "val", what + (bad ? " · " + bad + " failed" : "") + (last > first ? " · " + Math.round(last - first) + " s" : "")));
  row.title = "Click to show or hide these steps";
  row.onclick = () => { g.classList.toggle("folded"); drawMinimap(); };
  sum.append(row);
  g.prepend(sum);
  g.classList.add("foldable", "folded");
}

// The map down the conversation's edge: a tick for every step in its colour (failed ones red) and the part
// in view; click to go there.
let mapQueued = false;
function drawMinimap() {
  if (mapQueued) return;
  mapQueued = true;
  requestAnimationFrame(() => { mapQueued = false; paintMinimap(); });
}
function paintMinimap() {
  const map = $("minimap"), total = log.scrollHeight;
  map.hidden = total < log.clientHeight * 1.5;
  if (map.hidden) return;
  map.style.top = (log.offsetTop + 8) + "px";
  map.style.bottom = (log.parentElement.clientHeight - log.offsetTop - log.clientHeight + 8) + "px";
  const h = map.clientHeight, ticks = [];
  for (const s of log.querySelectorAll(":scope > .steps > .step:not(.sum)")) {
    const top = s.offsetParent ? s.offsetTop : s.parentElement.offsetTop;   // a folded step: where its block is
    const tick = el("i");
    tick.style.top = Math.min(h - 2, top / total * h) + "px";
    tick.style.background = s.classList.contains("bad") ? "var(--bad)" : s.classList.contains("pending") ? "var(--zxb-yellow)"
      : (s.step && s.step.bar.style.background) || "var(--idle)";
    ticks.push(tick);
  }
  const view = el("div", "view");
  view.style.top = log.scrollTop / total * h + "px";
  view.style.height = Math.max(6, log.clientHeight / total * h) + "px";
  map.replaceChildren(...ticks, view);
}
$("minimap").onclick = ev => {
  const r = $("minimap").getBoundingClientRect();
  log.scrollTop = (ev.clientY - r.top) / r.height * log.scrollHeight - log.clientHeight / 2;
};
log.addEventListener("scroll", drawMinimap);
addEventListener("resize", drawMinimap);

// -- the stage: the Spectrum fills the window ---------------------------------------------------------
// F (or the Stage button, or a double-click on the screen) puts the Spectrum on stage; the room around it
// takes the colour of its border, and a panel says what the agent is doing. F, Esc or the button leave.
const onStage = () => document.body.classList.contains("stage");
function setStage(on) {
  document.body.classList.toggle("stage", on);
  $("stageBtn").textContent = on ? "Leave stage" : "Stage";
  hideCells(); drawKeys(); drawStageSide();
  if (on) sampleBorder();
}
$("stageBtn").onclick = () => setStage(!onStage());
$("tvBox").ondblclick = () => setStage(!onStage());
document.addEventListener("keydown", ev => {
  if (ev.ctrlKey || ev.altKey || ev.metaKey || ev.defaultPrevented) return;
  const t = ev.target;
  if (t === $("tvBox") || /^(INPUT|TEXTAREA|SELECT)$/.test(t.tagName) || t.isContentEditable) return;   // typing elsewhere
  if (ev.key === "f" || ev.key === "F") { ev.preventDefault(); setStage(!onStage()); }
  else if (ev.key === "Escape" && onStage()) setStage(false);
});
function drawStageSide() {
  if (!onStage()) return;
  const lbls = el("div", "lbls");
  for (const s of [...log.querySelectorAll(":scope > .steps > .step:not(.sum)")].slice(-6)) {
    const item = el("span", "", s.querySelector(".lbl").textContent);
    item.style.setProperty("--c", s.classList.contains("pending") ? "var(--zxb-yellow)" : (s.step && s.step.bar.style.background) || "var(--idle)");
    lbls.append(item);
  }
  $("stageSide").replaceChildren(el("span", "cap", "Agent"), el("span", "what", $("statusText").textContent),
    el("span", "cap", "Latest steps"), lbls, el("span", "cap", "F or Esc to leave the stage"));
}
// The border's colour, read from the corner of the picture on show a few times a second.
let sampling = false;
const sampler = document.createElement("canvas");
sampler.width = sampler.height = 1;
async function sampleBorder() {
  if (sampling) return;
  sampling = true;
  const pen = sampler.getContext("2d", { willReadFrequently: true });
  while (onStage()) {
    try {
      const img = $("runFrame").hidden ? $("tv") : $("runFrame");          // the picture on show
      if (!img.hidden && img.naturalWidth && !document.hidden) {
        pen.drawImage(img, 2, 2, 1, 1, 0, 0, 1, 1);
        const [r, g, b] = pen.getImageData(0, 0, 1, 1).data;
        $("tvBox").style.setProperty("--glow", `rgba(${r}, ${g}, ${b}, .45)`);
      }
    } catch (err) { /* the next frame will do */ }
    await pause(400);
  }
  sampling = false;
  $("tvBox").style.removeProperty("--glow");
}

// Scanlines, if wanted (remembered on this device).
function setCrt(on) {
  $("tvBox").classList.toggle("crt", on);
  $("crtBtn").classList.toggle("on", on);
  saved.set("specdev_crt", on ? "1" : null);
}
$("crtBtn").onclick = ev => { ev.stopPropagation(); setCrt(!$("tvBox").classList.contains("crt")); };

// -- the keys being pressed: yours as you type, the agent's as it plays ---------------------------------
// Shown over the bottom of the screen while you type on it, while the agent presses keys or play-tests, and
// always on the stage. The agent's presses are played here from its script, so their timing is close, not exact.
const KEY_ROWS = [["1", "2", "3", "4", "5", "6", "7", "8", "9", "0"], ["Q", "W", "E", "R", "T", "Y", "U", "I", "O", "P"],
                  ["A", "S", "D", "F", "G", "H", "J", "K", "L", "ENTER"],
                  ["CAPS_SHIFT", "Z", "X", "C", "V", "B", "N", "M", "SYMBOL_SHIFT", "SPACE"]];
const KEY_TEXT = { CAPS_SHIFT: "CAPS", SYMBOL_SHIFT: "SYM", ENTER: "ENTER", SPACE: "SPACE" };
const agentKeys = new Set();
let agentPlaying = null;
function drawKeys() {
  const pad = $("zxkeys");
  if (!pad.childElementCount) {
    for (const keys of KEY_ROWS) {
      const row = el("div");
      for (const k of keys) { const cap = el("span", "", KEY_TEXT[k] || k); cap.dataset.key = k; row.append(cap); }
      pad.append(row);
    }
  }
  const down = new Set([...agentKeys, ...[...held.values()].flat()]);
  for (const cap of pad.querySelectorAll("span")) cap.classList.toggle("on", down.has(cap.dataset.key));
  pad.hidden = !(onStage() || document.activeElement === $("tvBox") || agentPlaying);
}
function playAgentKeys(script) {            // script: [[keys], frames], a frame being 1/50 s
  stopAgentKeys();
  const timers = agentPlaying = [];
  let t = 0;
  for (const [keys, frames] of script) {
    if (keys.length) {
      timers.push(setTimeout(() => { keys.forEach(k => agentKeys.add(k)); drawKeys(); }, t * 20));
      timers.push(setTimeout(() => { keys.forEach(k => agentKeys.delete(k)); drawKeys(); }, (t + frames) * 20));
    }
    t += frames;
  }
  timers.push(setTimeout(stopAgentKeys, t * 20 + 300));
  drawKeys();
}
function stopAgentKeys() {
  if (agentPlaying) agentPlaying.forEach(clearTimeout);
  agentPlaying = null; agentKeys.clear();
  drawKeys();
}
const chord = text => String(text).toUpperCase().split("+").filter(Boolean);
function scriptSteps(script) {               // play_test's script: wait N; hold KEYS N; tap KEYS
  return String(script || "").split(/[;\n]/).map(p => p.trim()).filter(Boolean).map(p => {
    let m;
    if ((m = /^wait\s+(\d+)/i.exec(p))) return [[], +m[1]];
    if ((m = /^hold\s+(\S+)\s+(\d+)/i.exec(p))) return [chord(m[1]), +m[2]];
    if ((m = /^tap\s+(\S+)/i.exec(p))) return [chord(m[1]), 3];
    return null;
  }).filter(Boolean);
}
function pressSteps(keys, hold) {            // press_keys: each chord held a few frames, then let go
  return (keys || []).flatMap(k => [[chord(k), hold || 3], [[], 3]]);
}

// -- scrubbing a play-test: move across its picture in the strip to play through the recording ------------
const decoded = new Map();                   // recording's address -> its frames (or null where it cannot be read)
function framesOf(url) {
  if (!decoded.has(url)) decoded.set(url, (async () => {
    const data = await (await fetch(url)).arrayBuffer();
    const reader = new ImageDecoder({ data, type: "image/gif" });
    await reader.tracks.ready;
    const frames = [];
    for (let i = 0; i < reader.tracks.selectedTrack.frameCount; i++) frames.push((await reader.decode({ frameIndex: i })).image);
    return frames;
  })().catch(() => null));
  return decoded.get(url);
}
async function scrub(url, pic, ev) {
  const frames = await framesOf(url);
  if (!frames || !frames.length) return;
  const r = pic.getBoundingClientRect();
  const i = Math.min(frames.length - 1, Math.max(0, Math.floor((ev.clientX - r.left) / r.width * frames.length)));
  const canvas = $("scrub"), frame = frames[i];
  canvas.width = frame.displayWidth; canvas.height = frame.displayHeight;
  canvas.getContext("2d").drawImage(frame, 0, 0);
  canvas.hidden = false;
  let mark = pic.lastChild && pic.lastChild.tagName === "B" ? pic.lastChild : null;
  if (!mark) { mark = el("b"); pic.append(mark); }
  mark.style.width = (i + 1) / frames.length * 100 + "%";
}

async function start() {
  try { auth = (await (await plainFetch("/api/config")).json()).auth; } catch (err) { /* follow() reports it */ }
  const code = new URLSearchParams(location.search).get("code");
  if (auth && code) {
    history.replaceState(null, "", "/");
    try {
      await getToken({ grant_type: "authorization_code", code, redirect_uri: here,
                       code_verifier: sessionStorage.getItem("specdev_verifier") || "" });
    } catch (err) { await toSignIn(); }
  }
  if (auth) await awake();
  showEmpty();
  setCrt(saved.get("specdev_crt") === "1");
  follow(); screen(); loadRail();
  paidFor();
}

// Back from Stripe's payment page: ?paid=<session> (ask the server to check it with Stripe and add the
// cycles; the webhook adds them anyway if this page never comes back), ?subscribed=<session> (the same for a
// plan), ?unpaid=1 (gave up), or from its billing portal: ?plan=1.
async function paidFor() {
  const query = new URLSearchParams(location.search), session = query.get("paid"), plan = query.get("subscribed");
  if (!session && !plan && !query.has("unpaid") && !query.has("plan")) return;
  history.replaceState(null, "", "/");
  if (query.has("plan")) { await openWallet(); return; }       // back from the billing portal
  if (!session && !plan) return;
  try {
    const reply = plan ? await post("/api/plan/confirm", { session: plan }) : await post("/api/topup/confirm", { session });
    showBudget(reply.budget);
    await openWallet();
  } catch (err) { tell(err); }
}
start();
