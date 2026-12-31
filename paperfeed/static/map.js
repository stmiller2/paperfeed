// The Map page, in two views. By tab, each tab is a target: the nearer the centre, the higher the score, and direction is
// the subtopic. All papers shows every paper once, with similar ones near each other.
// Uses find, all, icon, press and attempt from app.js. Kept in a block so its own names cannot clash with that file's.
{
const board = find("#targets");
const tip = find("#tip");
const about = find("#about");
const REASONS = [       // in the order of ranking.REASONS
  ["Meaning", "How much its title and abstract mean the same kind of thing as your picks, and not as your rejects"],
  ["Wording", "Words and phrases that go with your picks"],
  ["References", "Whether it cites the literature your picks cite"],
  ["Paper type", "Whether it offers what your picks offer, such as a new method, whatever its subject"],
  ["Looks like an overlapping tab", "It looks more like the picks of a tab on the same subject"],
];
let chart = { tabs: [], papers: {} };
let open = "";          // id of the tab shown alone, or "" for all
let chosen = null;      // { tab, spot } of the clicked paper
let targets = [];       // where each tab is drawn: { tab, x, y, radius }
let view = "tabs";      // or "space"
let space = null;       // the view of all papers, once loaded: { points, regions }
let only = "";          // id of the tab picked out in it
let camera = { x: 0.5, y: 0.5, closer: 1 };

const svg = (tag, attributes = {}, text = "") => {
  const node = document.createElementNS("http://www.w3.org/2000/svg", tag);
  Object.entries(attributes).forEach(([name, value]) => node.setAttribute(name, value));
  node.textContent = text;
  return node;
};
const make = (tag, className = "", text = "") => Object.assign(document.createElement(tag), { className, textContent: text });
const plural = (count, word) => `${count} ${word}${count === 1 ? "" : "s"}`;
const kindOf = (spot) => (spot.rating === 1 ? "pick" : spot.rating === -1 ? "reject" : spot.to_rate ? "to-rate" : "other");
const linkOf = (paper) => (paper.doi ? `https://doi.org/${paper.doi}` : paper.pmid ? `https://pubmed.ncbi.nlm.nih.gov/${paper.pmid}/` : "");

// ---------- drawing ----------

// The cutoff is always the same ring, whatever its score. 95 and up is the centre and 30 the edge.
const RING = 0.74;
const outward = (score, cutoff) => (score >= cutoff ? RING * (Math.max(0, 95 - score) / Math.max(95 - cutoff, 1)) ** 0.75
  : Math.min(1.03, RING + 0.06 + (0.94 - RING) * (cutoff - score) / Math.max(cutoff - 30, 1)));
const place = (target, turn, distance) => {
  const angle = (turn - 0.25) * 2 * Math.PI;
  return [target.x + Math.cos(angle) * distance * target.radius, target.y + Math.sin(angle) * distance * target.radius];
};
function arrange() {
  const [width, height] = [board.clientWidth, board.clientHeight];
  const shown = chart.tabs.filter((tab) => !open || tab.id === open);
  const [top, foot] = [10, 44];
  const [beside, between] = open ? [width > 600 ? 165 : 16, width > 600 ? 84 : 24] : [22, 62];        // room for names around a target
  let best = { radius: 0 };
  for (let columns = 1; columns <= shown.length; columns += 1) {
    const lines = Math.ceil(shown.length / columns);
    const radius = Math.min(width / columns / 2 - beside, ((height - top - foot) / lines - between) / 2);
    if (radius > best.radius) best = { radius, columns, lines };
  }
  best.radius = Math.max(best.radius, 40);
  best.columns ||= 1;
  best.lines ||= shown.length;
  const [cellWidth, cellHeight] = [width / best.columns, (height - top - foot) / best.lines];
  targets = shown.map((tab, i) => {
    const line = Math.floor(i / best.columns);
    const inLine = Math.min(best.columns, shown.length - line * best.columns);     // a short last line is centred
    return { tab, radius: best.radius, room: cellWidth, x: width / 2 + (i % best.columns - (inLine - 1) / 2) * cellWidth,
             y: top + (line + 0.5) * cellHeight + (open ? 0 : 22) };
  });
}
function wedge(target, start, end, distance) {
  const [x1, y1] = place(target, start, distance);
  const [x2, y2] = place(target, end, distance);
  const reach = target.radius * distance;
  return `M${target.x} ${target.y}L${x1} ${y1}A${reach} ${reach} 0 ${end - start > 0.5 ? 1 : 0} 1 ${x2} ${y2}Z`;
}
function mark(target, spot) {
  const kind = kindOf(spot);
  const [x, y] = place(target, spot.turn, outward(spot.score, target.tab.cutoff));
  const size = (open ? 1.45 : 1) * Math.min(1.15, Math.max(0.75, target.radius / (open ? 330 : 170)));
  const shape = kind === "reject" ? svg("path", { d: `M${x - 3.2 * size} ${y}h${6.4 * size}` })
    : svg("circle", { cx: x, cy: y, r: { pick: 3.9, "to-rate": 3.3, other: 1.6 }[kind] * size });
  shape.setAttribute("class", `spot ${kind}`);
  shape.dataset.paper = spot.paper;
  return shape;
}
function draw() {
  find("#zoom").hidden = view !== "space";
  find(".of-tabs").hidden = view === "space";
  if (view === "space") { drawSpace(); return; }
  arrange();
  board.setAttribute("viewBox", `0 0 ${board.clientWidth} ${board.clientHeight}`);
  board.classList.toggle("single", Boolean(open));
  board.replaceChildren(...targets.map((target) => {
    const { tab } = target;
    const group = svg("g", { class: "target", style: `--c: var(--tab-${tab.color})` });
    group.dataset.tab = tab.id;
    group.append(svg("circle", { class: "inside", cx: target.x, cy: target.y, r: target.radius * (RING + 0.03) }));
    if (open && tab.topics.length > 1) for (const topic of tab.topics) {
      const [[x1, y1], [x2, y2]] = [place(target, topic.end + 0.015, RING + 0.03), place(target, topic.end + 0.015, 1.03)];
      group.append(svg("path", { class: "slice", d: wedge(target, topic.start, topic.end, RING + 0.03) }),
        svg("path", { class: "spoke", d: `M${x1} ${y1}L${x2} ${y2}` }));
    }
    const order = { other: 0, reject: 1, "to-rate": 2, pick: 3 };
    group.append(...[...tab.spots].sort((a, b) => order[kindOf(a)] - order[kindOf(b)]).map((spot) => mark(target, spot)));
    if (tab.topics.length > 1 && target.radius > 110) for (const topic of tab.topics) {      // no room for keywords on a phone
      const turn = (topic.start + topic.end) / 2;
      const [x, y] = place(target, turn, open ? 1.09 : 0.98);
      const across = open ? Math.cos((turn - 0.25) * 2 * Math.PI) : 0;
      const label = svg("text", { class: "topic", x, y, "text-anchor": across > 0.3 ? "start" : across < -0.3 ? "end" : "middle" });
      label.append(...topic.name.split(", ").map((word, i) => svg("tspan", { x, dy: i ? "1.2em" : 0 }, word)));
      group.append(label);
    }
    if (!open) {
      const name = svg("g", { class: "target-name", tabindex: 0, role: "button", "aria-label": `Show ${tab.name} alone` });
      name.append(svg("text", { x: target.x, y: target.y - target.radius - 32 }, tab.name),
        svg("text", { class: "count", x: target.x, y: target.y - target.radius - 14 }, tab.to_rate ? `${tab.to_rate} to rate` : plural(tab.picks, "pick")));
      group.append(name);
    }
    return group;
  }), svg("g", { id: "links" }));
  fitLabels();
  choose(chosen);
  find("#map-back").hidden = !open;
}
// Keep labels inside the picture, move apart any that touch, and shorten tab names that do not fit.
function fitLabels() {
  all(".target-name text:first-child", board).forEach((name, i) => {
    const full = name.textContent;
    for (let length = full.length; name.getBBox().width > targets[i].room - 8 && length > 4; length -= 1) name.textContent = `${full.slice(0, length - 1).trim()}…`;
  });
  const taken = [];
  for (const label of all(".topic", board)) {
    const box = label.getBBox();
    const sideways = Math.max(6 - box.x, 0) + Math.min(board.clientWidth - 6 - box.x - box.width, 0);
    let down = 0;
    const clash = (other) => box.x + sideways < other.x + other.width + 4 && other.x < box.x + sideways + box.width + 4
      && box.y + down < other.y + other.height + 2 && other.y < box.y + down + box.height + 2;
    for (let turn = 0; turn < 6 && taken.some(clash); turn += 1) down += 9;
    label.setAttribute("transform", `translate(${sideways} ${down})`);
    taken.push({ x: box.x + sideways, y: box.y + down, width: box.width, height: box.height });
  }
}
// Marks a paper in every tab it appears in, and in the chosen tab the picks it is closest to.
function trace(id, tab) {
  if (view === "space") { traceInSpace(id, tab); return; }
  all(".spot.on, .spot.near", board).forEach((shape) => shape.classList.remove("on", "near"));
  const links = find("#links");
  links.replaceChildren();
  if (id === null) return;
  const here = [];
  for (const target of targets) {
    const spot = target.tab.spots.find((other) => other.paper === id);
    if (!spot) continue;
    find(`[data-tab="${target.tab.id}"] [data-paper="${id}"]`, board).classList.add("on");
    here.push(place(target, spot.turn, outward(spot.score, target.tab.cutoff)));
    if (target.tab.id !== tab) continue;
    for (const near of spot.near) {
      const pick = target.tab.spots.find((other) => other.paper === near);
      const shape = pick && find(`[data-tab="${tab}"] [data-paper="${near}"]`, board);
      if (!shape) continue;
      shape.classList.add("near");
      const [[x1, y1], [x2, y2]] = [here.at(-1), place(target, pick.turn, outward(pick.score, target.tab.cutoff))];
      links.append(svg("path", { class: "near", d: `M${x1} ${y1}L${x2} ${y2}` }));
    }
  }
  here.slice(1).forEach(([x, y], i) => {        // a slight bend keeps lines apart from the marks they pass
    const [fromX, fromY] = here[i];
    links.append(svg("path", { d: `M${fromX} ${fromY}Q${(fromX + x) / 2 - (y - fromY) * 0.12} ${(fromY + y) / 2 + (x - fromX) * 0.12} ${x} ${y}` }));
  });
}

// ---------- all papers ----------

const CLOSEST = 14;
const onScreen = (point) => {       // the map is stretched to fill the page, as its directions mean nothing
  const [width, height] = [board.clientWidth, board.clientHeight - 50];
  return [width / 2 + (point.x - camera.x) * width * 0.94 * camera.closer, height / 2 + 4 + (point.y - camera.y) * height * 0.95 * camera.closer];
};
function drawSpace() {
  board.setAttribute("viewBox", `0 0 ${board.clientWidth} ${board.clientHeight}`);
  board.classList.remove("single");
  find("#map-back").hidden = true;
  if (!space) { board.replaceChildren(svg("g", { id: "links" })); return; }
  const colors = new Map(chart.tabs.map((tab) => [tab.id, tab.color]));
  // Thousands of separate marks make zooming slow, so those that need no color of their own are drawn as one line each.
  const plain = ["other", "reject dim", "reject"].map((kind) => svg("path", { class: `spot ${kind}`, "data-kind": kind }));
  const marks = space.points.filter((point) => ["to-rate", "pick"].includes(point.kind)).sort((a, b) => (a.kind === "pick") - (b.kind === "pick"));
  board.replaceChildren(svg("g", { id: "links" }), ...plain, ...marks.map((point) => {
    point.shape = svg("circle", { class: `spot ${point.kind}`, r: point.kind === "pick" ? 3.7 : 3.1, style: `--c: var(--tab-${colors.get(point.tab)})` });
    point.seen = undefined;
    return point.shape;
  }), svg("circle", { id: "here", class: "spot on", r: 4 }), svg("g", { id: "regions" }));
  isolate(only);
  choose(chosen);
}
// Puts everything where the camera looks. Marks grow a little on the way in, far less than the distances between them.
function aim() {
  const half = 0.5 / camera.closer;
  camera.x = Math.min(1 - half * 0.6, Math.max(half * 0.6, camera.x));
  camera.y = Math.min(1 - half * 0.6, Math.max(half * 0.6, camera.y));
  if (camera.closer === 1) camera.x = camera.y = 0.5;
  const size = 1 + 0.28 * Math.log2(camera.closer);
  const lines = { other: [], reject: [], "reject dim": [] };
  for (const point of space.points) {
    const [x, y] = onScreen(point);
    const seen = x > -10 && y > -10 && x < board.clientWidth + 10 && y < board.clientHeight - 42;       // the legend is below
    if (!point.shape) {
      point.seen = seen;
      if (seen) lines[point.kind === "reject" && only && point.tab !== only ? "reject dim" : point.kind].push(point.kind === "reject"
        ? `M${(x - 3 * size).toFixed(1)} ${y.toFixed(1)}h${(6 * size).toFixed(1)}` : `M${x.toFixed(1)} ${y.toFixed(1)}h0`);
      continue;
    }
    if (seen !== point.seen) { point.shape.style.display = seen ? "" : "none"; point.seen = seen; }
    if (seen) point.shape.setAttribute("transform", `translate(${x.toFixed(1)} ${y.toFixed(1)}) scale(${size.toFixed(2)})`);
  }
  for (const [kind, parts] of Object.entries(lines)) find(`[data-kind="${kind}"]`, board).setAttribute("d", parts.join(""));
  find('[data-kind="other"]', board).style.strokeWidth = `${3 * size}px`;
  find('[data-kind="other"]', board).classList.toggle("dim", Boolean(only));
  const taken = [];
  const marked = space.points.filter((point) => point.seen && point.tab).map(onScreen);
  const names = find("#regions");
  names.replaceChildren();
  if (board.clientWidth > 600) for (const region of space.regions[camera.closer > 1.9 ? 1 : 0] || []) {
    const [x, y] = onScreen(region);
    if (x < 50 || y < 60 || x > board.clientWidth - 50 || y > board.clientHeight - 60) continue;
    const label = svg("text", { class: "topic", x, y, "text-anchor": "middle" });
    label.append(...region.name.split(", ").map((word, i) => svg("tspan", { x, dy: i ? "1.2em" : 0 }, word)));
    names.append(label);
    const { x: left, y: top, width, height } = label.getBBox();
    // Nearby, where it covers the fewest marks of your tabs and no other name
    let [best, least] = [null, Infinity];
    for (const [right, down] of [[0, 0], [0, -34], [0, 34], [-60, 0], [60, 0], [0, -62], [0, 62]]) {
      const box = { x: left + right, y: top + down, width, height };
      if (box.y < 4 || taken.some((other) => box.x < other.x + other.width + 6 && other.x < box.x + width + 6 && box.y < other.y + other.height + 4 && other.y < box.y + height + 4)) continue;
      const covered = marked.filter(([atX, atY]) => atX > box.x - 4 && atX < box.x + width + 4 && atY > box.y - 4 && atY < box.y + height + 4).length;
      if (covered < least) [best, least] = [{ ...box, right, down }, covered];
    }
    if (!best) { label.remove(); continue; }
    label.setAttribute("transform", `translate(${best.right} ${best.down})`);
    taken.push(best);
  }
  traceInSpace(chosen ? chosen.spot.paper : null, chosen?.tab?.id);
}
function zoom(by, at = [board.clientWidth / 2, board.clientHeight / 2]) {
  const closer = Math.min(CLOSEST, Math.max(1, camera.closer * by));
  const [width, height] = [board.clientWidth * 0.94, (board.clientHeight - 50) * 0.95];
  const [awayX, awayY] = [at[0] - board.clientWidth / 2, at[1] - (board.clientHeight - 50) / 2 - 4];      // keep what is under the pointer there
  camera.x += awayX / width * (1 / camera.closer - 1 / closer);
  camera.y += awayY / height * (1 / camera.closer - 1 / closer);
  camera.closer = closer;
  aim();
}
function isolate(tab) {
  only = tab;
  for (const point of space.points) point.shape?.classList.toggle("dim", Boolean(only) && point.tab !== only);
  aim();
}
function traceInSpace(id, tab) {
  all(".spot.on, .spot.near", board).forEach((shape) => shape.classList.remove("on", "near"));
  const links = find("#links");
  links.replaceChildren();
  const here = find("#here");
  if (!here) return;
  const from = id !== null && space.byId.get(id);
  here.style.display = from && !from.shape ? "" : "none";
  if (!from) return;
  if (from.shape) from.shape.classList.add("on");
  else { const [x, y] = onScreen(from); here.setAttribute("cx", x); here.setAttribute("cy", y); }
  const spot = chart.tabs.find((other) => other.id === tab)?.spots.find((other) => other.paper === id);
  for (const near of spot?.near || []) {
    const pick = space.byId.get(near);
    if (!pick) continue;
    pick.shape?.classList.add("near");
    const [[x1, y1], [x2, y2]] = [onScreen(from), onScreen(pick)];
    links.append(svg("path", { class: "near", d: `M${x1} ${y1}L${x2} ${y2}` }));
  }
}
function underInSpace(event) {
  const box = board.getBoundingClientRect();
  const [x, y] = [event.clientX - box.left, event.clientY - box.top];
  const weight = { pick: 0, "to-rate": 0, reject: 2, other: 4 };
  let [best, least] = [null, 13];
  for (const point of space?.points || []) {
    if (!point.seen || (only && point.tab !== only)) continue;
    const [atX, atY] = onScreen(point);
    const far = Math.hypot(atX - x, atY - y) + weight[point.kind];
    if (far < least) { least = far; best = point; }
  }
  return best && { point: best, tab: chart.tabs.find((tab) => tab.id === best.tab), spot: { paper: best.paper, score: best.score }, x, y };
}
// The paper in its own tab, or in the one that scores it highest, or in none
function chooseInSpace(paper, tabId) {
  const places = chart.tabs.map((tab) => ({ tab, spot: tab.spots.find((spot) => spot.paper === paper) })).filter(({ spot }) => spot);
  choose(places.find(({ tab }) => tab.id === tabId) || places.sort((a, b) => b.spot.score - a.spot.score)[0] || { tab: null, spot: { paper } });
}
async function loadSpace() {
  const response = await fetch("/map/space");
  if (!response.ok) throw new Error(`The papers could not be placed (${response.status}).`);
  const { spots, regions, papers } = await response.json();
  const kinds = { 1: "pick", [-1]: "reject", 2: "to-rate", 0: "other" };
  const points = spots.map(([paper, x, y, tab, score, kind]) => ({ paper, x, y, tab, score, kind: kinds[kind] }));
  chart.papers = { ...papers, ...chart.papers };
  space = { points, regions, byId: new Map(points.map((point) => [point.paper, point])) };
}
let spaceComing = null;
async function look(next) {
  view = next;
  try { localStorage.setItem("map-view", view); } catch {}
  all("#map-view > button").forEach((button) => press(button, button.dataset.view === view));
  placePill(find("#map-view"));
  find("#map-status").textContent = "Placing the papers. The first time takes a few seconds";
  find("#map-status").hidden = view !== "space" || Boolean(space);
  draw();
  drawPanel();
  if (view !== "space" || space) return;
  spaceComing ||= loadSpace();
  try { await spaceComing; } catch (error) { spaceComing = null; find("#map-status").textContent = error.message; return; }
  if (view === "space") { find("#map-status").hidden = true; draw(); }
}
find("#map-view").addEventListener("click", (event) => { const button = event.target.closest("button"); if (button) look(button.dataset.view); });
find("#zoom").addEventListener("click", (event) => { const button = event.target.closest("button"); if (button && space) zoom(Number(button.dataset.by)); });
let frame = 0;
let turned = 1;
board.addEventListener("wheel", (event) => {
  if (view !== "space" || !space) return;
  event.preventDefault();
  turned *= Math.exp(-event.deltaY * (event.ctrlKey ? 0.01 : 0.0022));
  const box = board.getBoundingClientRect();
  const at = [event.clientX - box.left, event.clientY - box.top];
  frame ||= requestAnimationFrame(() => { frame = 0; zoom(turned, at); turned = 1; });
}, { passive: false });
let drag = null;
let dragged = false;        // the click that ends a drag chooses nothing
board.addEventListener("pointerdown", (event) => {
  dragged = false;
  if (view === "space" && space && event.button === 0) drag = { x: event.clientX, y: event.clientY, from: { ...camera } };
});
addEventListener("pointerup", () => { drag = null; board.classList.remove("moving"); });
addEventListener("pointercancel", () => { drag = null; board.classList.remove("moving"); });
board.addEventListener("pointermove", (event) => {
  if (!drag) return;
  const [right, down] = [event.clientX - drag.x, event.clientY - drag.y];
  if (!dragged && Math.hypot(right, down) < 5) return;
  dragged = true;
  board.classList.add("moving");
  camera.x = drag.from.x - right / (board.clientWidth * 0.94 * camera.closer);
  camera.y = drag.from.y - down / ((board.clientHeight - 50) * 0.95 * camera.closer);
  tip.hidden = true;
  frame ||= requestAnimationFrame(() => { frame = 0; aim(); });
});

// ---------- the panel ----------

function heading(tab) {
  const button = Object.assign(make("button", "health-name"), { type: "button" });
  button.dataset.tab = tab.id;
  button.append(make("i", "dot"), tab.name, make("span", "tally", tab.to_rate ? `${tab.to_rate} to rate` : ""));
  return button;
}
function card(tab) {
  const box = make("article", "health");
  box.style.setProperty("--c", `var(--tab-${tab.color})`);
  box.append(open ? make("h2", "", tab.name) : heading(tab));
  const inside = [`${tab.picks_above} of ${plural(tab.picks, "pick")}`];
  if (tab.rejects) inside.push(`${tab.rejects_above} of ${plural(tab.rejects, "reject")}`);
  box.append(make("p", "", `Scoring ${tab.cutoff} or more: ${inside.join(", ")}.`));
  if (tab.words.length && open) box.append(make("h3", "", "Words your picks share"), make("p", "shared-words", tab.words.join(", ")));
  else if (tab.words.length) box.append(make("p", "shared-words", tab.words.slice(0, 8).join(", ")));
  for (const text of tab.remarks) {
    const note = make("p", "note");
    note.innerHTML = icon("alert");
    note.append(make("span", "", text));
    box.append(note);
  }
  return box;
}
function topicTable(tab) {
  const table = make("table", "topics");
  const head = make("tr");
  head.title = "Names only describe each group. They do not affect scores.";
  head.append(...["Subtopic", "Picks", "Rejects", "To rate"].map((name) => make("th", "", name)));
  table.append(head, ...tab.topics.map((topic, i) => {
    const line = make("tr");
    line.dataset.topic = i;
    line.append(...[topic.name || "Everything", topic.picks, topic.rejects, topic.to_rate].map((value) => make("td", "", String(value))));
    return line;
  }));
  return table;
}
function why(tab, spot) {
  const paper = chart.papers[spot.paper];
  const box = make("article", "why");
  if (tab) box.style.setProperty("--c", `var(--tab-${tab.color})`);
  const back = Object.assign(make("button", "text-button", "Back"), { type: "button", id: "why-back" });
  const title = make("h2");
  const url = linkOf(paper);
  if (url) {
    const link = Object.assign(make("a", "", `${paper.title} `), { href: url, target: "_blank", rel: "noopener" });
    link.insertAdjacentHTML("beforeend", icon("out"));
    title.append(link);
  } else title.textContent = paper.title;
  const meta = make("p", "meta");
  const { authors } = paper;
  meta.append(...[paper.journal, paper.date.slice(0, 7), authors.length > 1 ? `${authors[0]} … ${authors.at(-1)}` : authors[0]].filter(Boolean).map((text) => make("span", "", text)));
  const scores = make("ul", "card-scores");
  scores.append(...chart.tabs.map((other) => [other, other.spots.find((place) => place.paper === spot.paper)]).filter(([, found]) => found).map(([other, found]) => {
    const line = make("li");
    line.style.setProperty("--c", `var(--tab-${other.color})`);
    const button = Object.assign(make("button", "text-button", other.name), { type: "button" });
    button.dataset.why = other.id;
    press(button, other === tab);
    line.append(make("i", "dot"), button, make("small", "", { 1: "Pick", [-1]: "Reject" }[found.rating] || ""), make("span", "number", found.score));
    return line;
  }));
  box.append(back, title, meta, scores);
  if (!tab) { box.append(make("p", "hint", "Far from what any of your tabs look for.")); return box; }
  if (!spot.reasons) { box.append(make("p", "hint", "Re-rank to see what this score is made of.")); return box; }

  const most = Math.max(...spot.reasons.map(Math.abs), 1);
  const list = make("dl", "reasons");
  spot.reasons.forEach((points, i) => {
    if (!points) return;
    const line = make("div", points < 0 ? "less" : "");
    line.title = REASONS[i][1];
    const bar = make("i", "bar");
    bar.style.setProperty("--share", `${Math.abs(points) / most * 50}%`);
    line.append(make("dt", "", REASONS[i][0]), bar, make("dd", "number", `${points < 0 ? "−" : "+"}${Math.abs(points)}`));
    list.append(line);
  });
  const sum = make("div", "sum");
  sum.append(make("dt", "", "Score"), make("i"), make("dd", "number", spot.score));
  if (spot.score === 0) sum.title = "Scores stop at 0";
  list.append(sum);
  box.append(make("h3", "", `Why ${spot.score} in ${tab.name}`), list, make("p", "hint", "0 is an ordinary paper, 75 a typical pick."));
  if (spot.words.length) box.append(make("h3", "", "Words shared with your picks"), sharedWords(tab, spot.words));
  if (spot.near.length) {
    const near = make("ul", "near-picks");
    near.append(...spot.near.filter((id) => chart.papers[id]).map((id) => {
      const line = make("li");
      const button = Object.assign(make("button", "text-button", chart.papers[id].title), { type: "button" });
      button.dataset.near = id;
      line.append(button);
      return line;
    }));
    box.append(make("h3", "", "Closest picks"), near);
  }
  return box;
}
function drawPanel() {
  if (!chosen && view === "space") {
    const box = make("article", "health");
    box.append(...chart.tabs.map((tab) => {
      const button = heading(tab);
      button.style.setProperty("--c", `var(--tab-${tab.color})`);
      press(button, only === tab.id);
      return button;
    }));
    about.replaceChildren(box, make("p", "hint", `${space ? space.points.length.toLocaleString() : "All"} papers. Neighbours are similar. The size of a gap means little.`));
    return;
  }
  if (chosen) about.replaceChildren(why(chosen.tab, chosen.spot));
  else if (open) {
    const tab = chart.tabs.find((other) => other.id === open);
    about.replaceChildren(card(tab), ...(tab.topics.length > 1 ? [topicTable(tab)] : []));
  } else about.replaceChildren(...chart.tabs.map(card));
}
function choose(next) {
  chosen = next;
  trace(chosen ? chosen.spot.paper : null, chosen?.tab?.id);
  drawPanel();
}
function pickOut(tabId, paperId) {
  const tab = chart.tabs.find((other) => other.id === tabId);
  const spot = tab.spots.find((other) => other.paper === paperId);
  if (spot) choose({ tab, spot });
}
function show(tab) {
  open = tab;
  if (chosen && open && chosen.tab.id !== open) chosen = null;
  draw();
  about.scrollTop = 0;
}

// ---------- pointing ----------

function under(event) {
  const box = board.getBoundingClientRect();
  const [x, y] = [event.clientX - box.left, event.clientY - box.top];
  const target = targets.find((other) => Math.hypot(other.x - x, other.y - y) < other.radius * 1.06);
  if (!target) return null;
  const weight = { pick: 0, "to-rate": 0, reject: 2, other: 4 };     // marked papers are easier to hit
  let [best, least] = [null, 13];
  for (const spot of target.tab.spots) {
    const [atX, atY] = place(target, spot.turn, outward(spot.score, target.tab.cutoff));
    const far = Math.hypot(atX - x, atY - y) + weight[kindOf(spot)];
    if (far < least) { least = far; best = spot; }
  }
  return { tab: target.tab, spot: best, x, y };
}
board.addEventListener("pointermove", (event) => {
  if (event.pointerType !== "mouse" || drag) return;
  const found = view === "space" ? underInSpace(event) : under(event);
  board.style.cursor = found && (found.spot || !open) ? "pointer" : "";
  tip.hidden = !found?.spot;
  if (!found?.spot) { trace(chosen ? chosen.spot.paper : null, chosen?.tab?.id); return; }
  const tabId = found.tab?.id || "";
  if (Number(tip.dataset.paper) !== found.spot.paper || tip.dataset.tab !== tabId) {
    tip.dataset.paper = found.spot.paper;
    tip.dataset.tab = tabId;
    tip.replaceChildren(make("b", "", chart.papers[found.spot.paper].title), ...(tabId ? [make("span", "number", found.spot.score)] : []));
  }
  trace(found.spot.paper, tabId);
  const left = found.x + 16 + tip.offsetWidth > board.clientWidth ? found.x - tip.offsetWidth - 16 : found.x + 16;
  tip.style.left = `${Math.max(8, left)}px`;
  tip.style.top = `${Math.max(8, Math.min(found.y - 12, board.clientHeight - tip.offsetHeight - 8))}px`;
});
board.addEventListener("pointerleave", () => { tip.hidden = true; trace(chosen ? chosen.spot.paper : null, chosen?.tab?.id); });
board.addEventListener("click", (event) => {
  if (view === "space") {
    tip.hidden = true;
    if (dragged) return;
    const found = underInSpace(event);
    if (found) chooseInSpace(found.spot.paper, found.tab?.id);
    else choose(null);
    return;
  }
  const name = event.target.closest(".target-name");
  if (name) { show(name.closest(".target").dataset.tab); return; }
  const found = under(event);
  tip.hidden = true;
  if (found?.spot) choose({ tab: found.tab, spot: found.spot });
  else if (found && !open) show(found.tab.id);
  else choose(null);
});
board.addEventListener("keydown", (event) => {
  const name = event.target.closest(".target-name");
  if (name && ["Enter", " "].includes(event.key)) { event.preventDefault(); show(name.closest(".target").dataset.tab); }
});
addEventListener("keydown", (event) => {
  if (event.key !== "Escape") return;
  if (chosen) choose(null);
  else if (view === "space") {
    if (only) { isolate(""); drawPanel(); } else if (space) { camera.closer = 1; aim(); }
  } else if (open) show("");
});
find("#map-back").addEventListener("click", () => show(""));
about.addEventListener("click", (event) => {
  const button = event.target.closest("button");
  if (!button) return;
  if (button.id === "why-back") choose(null);
  else if (button.dataset.near) pickOut(chosen.tab.id, Number(button.dataset.near));
  else if (button.dataset.why) { if (open && open !== button.dataset.why) open = button.dataset.why; const { paper } = chosen.spot; draw(); pickOut(button.dataset.why, paper); }
  else if (button.dataset.tab && view === "space") { if (space) isolate(only === button.dataset.tab ? "" : button.dataset.tab); drawPanel(); }
  else if (button.dataset.tab) show(button.dataset.tab);
});
// Pointing at a subtopic in the table lights up its slice.
const light = (event, on) => {
  const line = event.target.closest?.("[data-topic]");
  if (line) all(".slice", board)[line.dataset.topic]?.classList.toggle("on", on);
};
about.addEventListener("mouseover", (event) => light(event, true));
about.addEventListener("mouseout", (event) => light(event, false));

// ---------- loading ----------

async function loadMap() {
  const response = await fetch("/map/data");
  if (!response.ok) { find("#map-status").textContent = `The map could not be drawn (${response.status}).`; return; }
  chart = await response.json();
  if (!chart.tabs.some((tab) => tab.spots.length)) { find("#map-status").textContent = "Nothing to map yet. Add picks and update first."; return; }
  find("#map-status").hidden = true;
  find("#legend").hidden = false;
  let last = "";
  try { last = localStorage.getItem("map-view") || ""; } catch {}
  look(last === "space" ? "space" : "tabs");
  new ResizeObserver(draw).observe(board);
  if (view === "tabs") { spaceComing = loadSpace(); spaceComing.catch(() => { spaceComing = null; }); }      // ready by the time you want it
}
attempt(loadMap);
}
