// Tiny SVG charts for the prototype: thin marks, recessive grid, hover tooltips, one y-axis each.
const SVGNS = "http://www.w3.org/2000/svg";
function el(tag, attrs = {}, parent) {
  const e = document.createElementNS(SVGNS, tag);
  for (const [k, v] of Object.entries(attrs)) e.setAttribute(k, v);
  if (parent) parent.appendChild(e);
  return e;
}
function niceMax(v) { const p = 10 ** Math.floor(Math.log10(v || 1)); const m = v / p; return (m <= 1 ? 1 : m <= 2 ? 2 : m <= 2.5 ? 2.5 : m <= 5 ? 5 : 10) * p; }
function tipFor(host) {
  let t = host.querySelector(".tip");
  if (!t) { t = document.createElement("div"); t.className = "tip"; t.hidden = true; host.appendChild(t); }
  return t;
}
function placeTip(host, tip, x, y) {
  const w = host.clientWidth; tip.hidden = false;
  const tw = tip.offsetWidth; tip.style.left = Math.min(Math.max(0, x + 12), w - tw) + "px"; tip.style.top = Math.max(0, y - 10) + "px";
}

// lines over time. series: [{name, color, values}], labels: x labels, fmt: value formatter
function lineChart(host, { series, labels, fmt = v => v, height = 220, yTicks = 4, endLabels = true, W = 640 }) {
  host.classList.add("chart"); host.innerHTML = "";
  const H = height, L = 46, R = endLabels ? 92 : 12, T = 10, Bm = 24;
  const max = niceMax(Math.max(...series.flatMap(s => s.values)) * 1.05);
  const x = i => L + (W - L - R) * i / (labels.length - 1), y = v => T + (H - T - Bm) * (1 - v / max);
  const svg = el("svg", { viewBox: `0 0 ${W} ${H}`, role: "img", "aria-label": series.map(s => s.name).join(" and ") + " by day" }, host);
  const grid = el("g", { class: "grid" }, svg), axis = el("g", { class: "axis" }, svg);
  for (let i = 0; i <= yTicks; i++) { const v = max * i / yTicks; el("line", { x1: L, x2: W - R, y1: y(v), y2: y(v) }, grid); el("text", { x: L - 6, y: y(v) + 3, "text-anchor": "end" }, axis).textContent = fmt(v); }
  labels.forEach((lb, i) => { if (i % Math.ceil(labels.length / 6) === 0 || i === labels.length - 1) el("text", { x: x(i), y: H - 6, "text-anchor": "middle" }, axis).textContent = lb; });
  const ends = [];
  series.forEach(s => {
    el("path", { d: s.values.map((v, i) => (i ? "L" : "M") + x(i).toFixed(1) + " " + y(v).toFixed(1)).join(""), fill: "none", stroke: s.color, "stroke-width": 2, "stroke-linejoin": "round", "stroke-linecap": "round" }, svg);
    ends.push({ s, y: y(s.values.at(-1)) });
  });
  if (endLabels) {   // direct labels at the line ends, nudged apart
    ends.sort((a, b) => a.y - b.y); for (let i = 1; i < ends.length; i++) if (ends[i].y - ends[i - 1].y < 14) ends[i].y = ends[i - 1].y + 14;
    ends.forEach(e => { const t = el("text", { x: W - R + 8, y: e.y + 4, class: "lbl" }, svg); t.textContent = e.s.name; });
  }
  const cross = el("line", { y1: T, y2: H - Bm, stroke: "#6f727b", "stroke-width": 1, visibility: "hidden" }, svg);
  const dots = series.map(s => el("circle", { r: 4.5, fill: s.color, stroke: "#18191d", "stroke-width": 2, visibility: "hidden" }, svg));
  const tip = tipFor(host);
  const hit = el("rect", { x: L, y: T, width: W - L - R, height: H - T - Bm, fill: "transparent" }, svg);
  hit.addEventListener("mousemove", ev => {
    const b = svg.getBoundingClientRect(), px = (ev.clientX - b.left) * W / b.width;
    const i = Math.max(0, Math.min(labels.length - 1, Math.round((px - L) / (W - L - R) * (labels.length - 1))));
    cross.setAttribute("x1", x(i)); cross.setAttribute("x2", x(i)); cross.setAttribute("visibility", "visible");
    series.forEach((s, k) => { dots[k].setAttribute("cx", x(i)); dots[k].setAttribute("cy", y(s.values[i])); dots[k].setAttribute("visibility", "visible"); });
    tip.innerHTML = `<div class="k">${labels[i]}</div>` + series.map(s => `<div class="row"><span><i class="key" style="background:${s.color}"></i>${s.name}</span><b class="num">${fmt(s.values[i])}</b></div>`).join("");
    placeTip(host, tip, x(i) * b.width / W, ev.clientY - host.getBoundingClientRect().top);
  });
  hit.addEventListener("mouseleave", () => { tip.hidden = true; cross.setAttribute("visibility", "hidden"); dots.forEach(d => d.setAttribute("visibility", "hidden")); });
}

// horizontal bars with optional reference markers. rows: [{label, value, color, note}]; refs: [{value, label, color}]
function barChart(host, { rows, refs = [], fmt = v => v, max, rowH = 34, W = 640 }) {
  host.classList.add("chart"); host.innerHTML = "";
  const L = 80, R = 60, H = rows.length * rowH + 22;
  max = max || niceMax(Math.max(...rows.map(r => r.value), ...refs.map(r => r.value)) * 1.1);
  const x = v => L + (W - L - R) * v / max;
  const svg = el("svg", { viewBox: `0 0 ${W} ${H}`, role: "img", "aria-label": rows.map(r => `${r.label} ${fmt(r.value)}`).join(", ") }, host);
  const tip = tipFor(host);
  rows.forEach((r, i) => {
    const y0 = i * rowH + 6, bh = 14;
    el("text", { x: L - 10, y: y0 + bh / 2 + 4, "text-anchor": "end", class: "lbl" }, svg).textContent = r.label;
    const w = Math.max(2, x(r.value) - L);
    el("path", { d: `M${L} ${y0}h${w - 4}a4 4 0 0 1 4 4v${bh - 8}a4 4 0 0 1 -4 4h${-(w - 4)}z`, fill: r.color }, svg);
    el("text", { x: x(r.value) + 6, y: y0 + bh / 2 + 4, class: "val" }, svg).textContent = fmt(r.value);
    const hit = el("rect", { x: 0, y: y0 - 8, width: W, height: rowH, fill: "transparent" }, svg);
    hit.addEventListener("mousemove", ev => { tip.innerHTML = `<div class="k">${r.label}</div><div class="row"><span>${r.metric || "value"}</span><b class="num">${fmt(r.value)}</b></div>${r.note ? `<div class="k" style="margin:4px 0 0">${r.note}</div>` : ""}`; const hb = host.getBoundingClientRect(); placeTip(host, tip, ev.clientX - hb.left, ev.clientY - hb.top); });
    hit.addEventListener("mouseleave", () => tip.hidden = true);
  });
  refs.forEach((f, k) => {   // labels either side of their line, so two close markers don't collide
    el("line", { x1: x(f.value), x2: x(f.value), y1: 0, y2: H - 18, stroke: f.color || "#8e9099", "stroke-width": 1.5, "stroke-dasharray": "4 3" }, svg);
    el("text", { x: x(f.value) + (k % 2 ? 4 : -4), y: H - 4, "text-anchor": k % 2 ? "start" : "end", class: "val" }, svg).textContent = f.label;
  });
}

// histogram of values into bins, with an optional marker (e.g. the per-request cap)
function histogram(host, { values, bins, color = "var(--s1)", marker, fmtBin, height = 180, W = 640 }) {
  host.classList.add("chart"); host.innerHTML = "";
  const counts = bins.slice(0, -1).map((b, i) => values.filter(v => v >= b && v < bins[i + 1]).length);
  const H = height, L = 36, R = 10, T = 10, Bm = 26, n = counts.length;
  const max = niceMax(Math.max(...counts) * 1.05), bw = (W - L - R) / n;
  const y = v => T + (H - T - Bm) * (1 - v / max);
  const svg = el("svg", { viewBox: `0 0 ${W} ${H}`, role: "img", "aria-label": "Requests by size in cycles" }, host);
  const grid = el("g", { class: "grid" }, svg), axis = el("g", { class: "axis" }, svg);
  for (let i = 0; i <= 3; i++) { const v = max * i / 3; el("line", { x1: L, x2: W - R, y1: y(v), y2: y(v) }, grid); el("text", { x: L - 6, y: y(v) + 3, "text-anchor": "end" }, axis).textContent = Math.round(v); }
  const tip = tipFor(host);
  counts.forEach((c, i) => {
    const x0 = L + i * bw + 1, w = bw - 2, top = y(c), h = H - Bm - top;   // 2px gap between bars
    const over = marker && bins[i] >= marker.value;
    if (h > 0 && h < 6) el("rect", { x: x0, y: top, width: w, height: h, fill: over ? (marker.color || color) : color }, svg);
    else if (h > 0) el("path", { d: `M${x0} ${H - Bm}v${-(h - 4)}a4 4 0 0 1 4 -4h${w - 8}a4 4 0 0 1 4 4v${h - 4}z`, fill: over ? (marker.color || color) : color }, svg);
    if (i % 2 === 0 || i === n - 1) el("text", { x: x0 + w / 2, y: H - 8, "text-anchor": "middle" }, axis).textContent = fmtBin ? fmtBin(bins[i]) : bins[i];
    const hit = el("rect", { x: x0, y: T, width: w, height: H - T - Bm, fill: "transparent" }, svg);
    hit.addEventListener("mousemove", ev => { tip.innerHTML = `<div class="k">${bins[i]}–${bins[i + 1]} cycles</div><div class="row"><span>requests</span><b class="num">${c}</b></div>`; const hb = host.getBoundingClientRect(); placeTip(host, tip, ev.clientX - hb.left, ev.clientY - hb.top); });
    hit.addEventListener("mouseleave", () => tip.hidden = true);
  });
  if (marker) {
    const i = bins.findIndex(b => b >= marker.value), mx = L + i * bw;
    el("line", { x1: mx, x2: mx, y1: T, y2: H - Bm, stroke: "#ffd400", "stroke-width": 1.5, "stroke-dasharray": "4 3" }, svg);
    el("text", { x: mx + 6, y: T + 10, class: "lbl" }, svg).textContent = marker.label;
  }
  return counts;
}

// a row of tiny bars (sparkline) for stat tiles
function spark(values, color = "var(--s1)") {
  const W = 120, H = 28, max = Math.max(...values) || 1, bw = W / values.length;
  return `<svg viewBox="0 0 ${W} ${H}" width="120" height="28" aria-hidden="true">` +
    values.map((v, i) => `<rect x="${(i * bw + .5).toFixed(1)}" y="${(H - v / max * H).toFixed(1)}" width="${(bw - 1).toFixed(1)}" height="${(v / max * H).toFixed(1)}" rx="1" fill="${color}"/>`).join("") + `</svg>`;
}
