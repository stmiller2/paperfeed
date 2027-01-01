const find = (selector, root = document) => root.querySelector(selector);
const all = (selector, root = document) => [...root.querySelectorAll(selector)];
const TABS = JSON.parse(find("#tabs-data").textContent);
const paperOf = (element) => Number(element.closest("[data-paper]").dataset.paper);
const pressed = (element) => element.getAttribute("aria-pressed") === "true";
const press = (element, on) => element.setAttribute("aria-pressed", String(on));
const icon = (name) => `<svg class="icon" aria-hidden="true"><use href="#i-${name}"/></svg>`;
const quick = matchMedia("(prefers-reduced-motion: reduce)");

async function post(url, body = {}) {
  const response = await fetch(url, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
  if (!response.ok) throw new Error(`The app answered with an error (${response.status}).`);
  if (["/ratings/assign", "/journals"].includes(url)) find("#rerank").classList.add("due");      // the ranking is behind
  return response.json();
}

// ---------- messages ----------

// Every message leaves by itself, after long enough to read it. The clock waits while you point at it or tab into it.
function expire(box, least = 0) {
  const seconds = Math.max(least, Math.min(40, 4 + box.textContent.trim().length / 20 + 3 * all("button:not(.close)", box).length));
  let timer;
  const start = () => { clearTimeout(timer); timer = setTimeout(() => dismiss(box), seconds * 1000); };
  const wait = () => clearTimeout(timer);
  box.addEventListener("pointerenter", wait);
  box.addEventListener("pointerleave", start);
  box.addEventListener("focusin", wait);
  box.addEventListener("focusout", start);
  start();
}
function dismiss(box) {
  if (!box.isConnected) return;
  const leave = box.animate([{ height: `${box.offsetHeight}px`, opacity: 1 }, { height: 0, opacity: 0, paddingBlock: 0, marginBlock: 0 }], { duration: quick.matches ? 1 : 260, easing: "ease-in" });
  box.style.overflow = "hidden";
  leave.onfinish = () => box.remove();
}
function toast(text, label, action, least) {
  const box = document.createElement("div");
  box.className = "toast";
  box.append(text);
  if (label) {
    const button = document.createElement("button");
    button.textContent = label;
    button.addEventListener("click", () => { box.remove(); attempt(action); });
    box.append(button);
  }
  all("#toasts .toast").forEach((old) => old.remove());
  find("#toasts").append(box);
  expire(box, least);
}
all("#toasts .toast, #report").forEach((box) => expire(box));
async function attempt(action) {
  try { await action(); } catch (error) { toast(`That did not work. ${error.message}`); }
}

// ---------- tab strips: a highlight that slides, and scrolling ----------

const currentIn = (strip) => find(':scope > [aria-current], :scope > [aria-pressed="true"]', strip);

function placePill(strip, { glide = true, reveal = false } = {}) {
  const item = currentIn(strip), pill = find(".pill", strip);
  pill.hidden = !item;                 // the current tab is in the other group
  if (!item || !strip.offsetWidth) return;
  strip.classList.toggle("still", !glide);
  pill.style.setProperty("--c", item.style.getPropertyValue("--c") || "var(--neutral)");
  pill.style.width = `${item.offsetWidth}px`;
  pill.style.transform = `translateX(${item.offsetLeft + (item.dragOffset || 0)}px)`;
  if (reveal) strip.scrollTo({ left: item.offsetLeft - (strip.clientWidth - item.offsetWidth) / 2, behavior: glide && !quick.matches ? "smooth" : "instant" });
  if (!glide) { void pill.offsetWidth; strip.classList.remove("still"); }
}
function markEdges(strip) {
  strip.classList.toggle("more-left", strip.scrollLeft > 4);
  strip.classList.toggle("more-right", strip.scrollLeft + strip.clientWidth < strip.scrollWidth - 4);
}
all(".strip").forEach((strip) => {
  placePill(strip, { glide: false, reveal: true });
  strip.addEventListener("scroll", () => markEdges(strip), { passive: true });
  new ResizeObserver(() => { placePill(strip, { glide: false }); markEdges(strip); }).observe(strip);
});
function choose(strip, item) {
  all(":scope > button", strip).forEach((button) => press(button, button === item));
  placePill(strip, { reveal: true });
}

// ---------- dragging to reorder ----------

// Works with a mouse, with a long press on touch, and with arrow keys on the handle (Alt + arrow on a feed tab).
function sortable(list, { items, handle, axis, done }) {
  const horizontal = axis === "x";
  const place = (item) => (horizontal ? item.offsetLeft : item.offsetTop);
  const size = (item) => (horizontal ? item.offsetWidth : item.offsetHeight);
  const pointer = (event) => {
    const box = list.getBoundingClientRect();
    return horizontal ? event.clientX - box.left + list.scrollLeft : event.clientY - box.top;
  };
  const siblings = () => all(items, list);
  let drag = null;

  function move(item, change) {        // reorder the page, and let displaced neighbours glide into place
    const before = new Map(siblings().map((other) => [other, place(other)]));
    change();
    siblings().forEach((other) => {
      const shift = before.get(other) - place(other);
      if (other === item || !shift || quick.matches) return;
      other.animate([{ transform: `translate${axis.toUpperCase()}(${shift}px)` }, { transform: "none" }], { duration: 200, easing: "ease-out" });
    });
  }
  function begin() {
    drag.active = true;
    drag.item.classList.add("dragging");
    list.setPointerCapture(drag.id);         // on the list, because moving the item in the page would drop it
  }
  function follow(event) {
    const { item, grab } = drag;
    const position = pointer(event) - grab;
    const middle = position + size(item) / 2;
    const others = siblings().filter((other) => other !== item);
    const next = others.find((other) => middle < place(other) + size(other) / 2);
    const last = others.at(-1);
    if (next && next !== item.nextElementSibling) move(item, () => next.before(item));
    else if (!next && last && item.previousElementSibling !== last) move(item, () => last.after(item));
    item.dragOffset = position - place(item);
    item.style.transform = `translate${axis.toUpperCase()}(${item.dragOffset}px)`;
    if (horizontal) {
      placePill(list, { glide: false });
      const box = list.getBoundingClientRect();
      if (event.clientX > box.right - 40) list.scrollLeft += 8;
      if (event.clientX < box.left + 40) list.scrollLeft -= 8;
    }
  }
  list.addEventListener("pointerdown", (event) => {
    const start = event.target.closest(handle);
    const item = start?.closest(items);
    if (!item || event.button || !list.contains(item)) return;
    drag = { item, id: event.pointerId, x: event.clientX, y: event.clientY, grab: pointer(event) - place(item), active: false, order: siblings() };
    if (event.pointerType === "touch") drag.timer = setTimeout(() => drag && begin(), 350);
  });
  list.addEventListener("pointermove", (event) => {
    if (!drag || event.pointerId !== drag.id) return;
    const far = Math.hypot(event.clientX - drag.x, event.clientY - drag.y) > 5;
    if (!drag.active && far) {
      if (event.pointerType === "touch") { clearTimeout(drag.timer); drag = null; return; }      // a swipe scrolls
      begin();
    }
    if (drag.active) follow(event);
  });
  const finish = () => {
    if (!drag) return;
    const { item, active, order, timer } = drag;
    clearTimeout(timer);
    drag = null;
    if (!active) return;
    const from = item.dragOffset || 0;
    item.dragOffset = 0;
    item.style.transform = "";
    item.classList.remove("dragging");
    if (!quick.matches) item.animate([{ transform: `translate${axis.toUpperCase()}(${from}px)` }, { transform: "none" }], { duration: 200, easing: "ease-out" });
    if (horizontal) placePill(list);
    const swallow = (event) => { event.preventDefault(); event.stopPropagation(); };      // the click that ends a drag
    addEventListener("click", swallow, true);
    setTimeout(() => removeEventListener("click", swallow, true), 0);
    if (siblings().some((other, i) => other !== order[i])) done();
  };
  list.addEventListener("pointerup", finish);
  list.addEventListener("pointercancel", finish);
  list.addEventListener("touchmove", (event) => { if (drag?.active) event.preventDefault(); }, { passive: false });
  list.addEventListener("dragstart", (event) => event.preventDefault());
  list.addEventListener("contextmenu", (event) => { if (drag?.active) event.preventDefault(); });
  list.addEventListener("keydown", (event) => {
    const step = { [horizontal ? "ArrowLeft" : "ArrowUp"]: -1, [horizontal ? "ArrowRight" : "ArrowDown"]: 1 }[event.key];
    const start = event.target.closest(handle);
    const item = start?.closest(items);
    if (!item || !step || (horizontal && !event.altKey)) return;
    event.preventDefault();
    const row = siblings();
    const other = row[row.indexOf(item) + step];
    if (!other) return;
    move(item, () => (step < 0 ? other.before(item) : other.after(item)));
    start.focus();
    if (horizontal) placePill(list);
    done();
  });
}

// ---------- feed ----------

const feedTabs = find("#feed-tabs");         // holds one strip for topic tabs and one for author tabs
const currentTab = () => find("a[aria-current]", feedTabs);
const placePills = (how) => all(".strip", feedTabs).forEach((strip) => placePill(strip, how));
let loading = null;

// Feed pages already fetched, by address. The app confirms that one is still right (its tag) before it is shown again.
const pages = new Map();
async function getPage(url, signal) {
  const had = pages.get(url);
  const response = await fetch(url, { signal, headers: had ? { "If-None-Match": had.tag } : {} });
  if (response.status === 304) return had.page;
  if (!response.ok) throw new Error();
  const page = new DOMParser().parseFromString(await response.text(), "text/html");
  pages.set(url, { tag: response.headers.get("ETag"), page });
  return page;
}
// While nothing else is going on, get the other tabs ready, so that switching is instant.
let idle;
let more = 0;           // how many papers below the cutoff "Show more" asked for
function getReady() {
  clearTimeout(idle);
  idle = setTimeout(async () => {
    try {
      const turn = idle;
      for (const link of all("a", feedTabs)) if (turn === idle && !link.hasAttribute("aria-current")) await getPage(feedUrl(link.pathname));
    } catch {}        // opening the tab will say what is wrong
  }, 1200);
}

async function showFeed(url, { push = true } = {}) {
  loading?.abort();
  loading = new AbortController();
  find("#view").classList.add("loading");
  try {
    const page = await getPage(url, loading.signal);
    looking += 1;
    undos.length = 0;
    find("#view").replaceWith(document.importNode(find("#view", page), true));
    showAround(page);
    document.title = page.title;
    if (push) history.pushState(null, "", url);
    getReady();
  } catch (error) {
    if (error.name !== "AbortError") location.href = url;
  }
}
function feedUrl(path = location.pathname, extra = {}) {
  const form = new FormData(find(".view"));
  return `${path}?${new URLSearchParams({ ...Object.fromEntries(form), ...extra })}`;
}
find('nav a[href="/map"]').addEventListener("pointerenter", () => fetch("/map/data").catch(() => {}), { once: true });      // a head start: the app remembers it
if (feedTabs) {
  getReady();
  const select = (path) => {
    all("a", feedTabs).forEach((link) => link.toggleAttribute("aria-current", link.pathname === path));
    currentTab()?.setAttribute("aria-current", "page");
    placePills({ reveal: true });
  };
  feedTabs.addEventListener("click", (event) => {
    const link = event.target.closest("a");
    if (!link || event.metaKey || event.ctrlKey || event.shiftKey) return;
    event.preventDefault();
    select(link.pathname);
    all(".pane").forEach((pane) => pane.scrollTo({ top: 0 }));
    more = 0;
    showFeed(feedUrl(link.pathname));
  });
  addEventListener("popstate", () => { more = 0; select(location.pathname); showFeed(location.href, { push: false }); });
  find(".view").addEventListener("change", () => { more = 0; showFeed(feedUrl()); });
  for (const strip of all(".strip", feedTabs)) sortable(strip, { items: "a[data-tab]", handle: "a[data-tab]", axis: "x",
    done: () => attempt(() => post("/tabs/order", { tabs: all("a[data-tab]", feedTabs).map((link) => link.dataset.tab) })) });
}

async function rerank() {
  const button = find("#rerank");
  if (button.classList.contains("busy")) return;
  button.classList.add("busy");
  try {
    await post("/rerank");
    button.classList.remove("due");
    if (feedTabs) await catchUp();
    else if (find(".map-page")) location.reload();
    else toast("Re-ranked", "Open feed", () => { location.href = "/"; });
  } finally { button.classList.remove("busy"); }
}
// A paper you rate or skip folds away at once, and the ones below close the gap. Nothing else on the screen moves: look()
// asks how the tab is ranked now and renews only the part of the list below the screen, so that what you scroll to next is
// up to date. Papers on the screen get their new score, and one that no longer belongs is marked, but they keep their places.
let looking = 0;        // goes up with every look and every change of the list, so that a late answer is ignored
const address = () => feedUrl(undefined, more ? { more } : {});
async function look() {
  looking += 1;
  const turn = looking;
  await new Promise((resolve) => setTimeout(resolve, 350));        // several ratings in a row need one look, and the paper folds away first
  if (turn !== looking) return;
  const page = await getPage(address());
  if (turn !== looking) return;
  // A tab that follows authors has a fixed order, so only the paper you skipped or put back moves
  if (find("#view .above > .paper:not([hidden])") && !find("#view.by-author")) renewBelow(page); else rearrange(page);
  getReady();
}
async function catchUp() {
  looking += 1;
  const turn = looking;
  const page = await getPage(address());
  if (turn === looking) rearrange(page);
  getReady();
}
function renewBelow(page) {
  const list = find("#view .above");
  const fresh = all("#view .above > .paper", page);
  const now = new Set(fresh.map(paperOf)), { cutoff } = find("#view", page).dataset;
  const rows = all(":scope > .paper", list);
  const edge = Math.min(innerHeight, find("#to-rate").getBoundingClientRect().bottom) + 60;
  const held = rows.slice(0, rows.findLastIndex((row) => !row.hidden && (row.getBoundingClientRect().top < edge || row.contains(document.activeElement) || isOpen(row))) + 1);
  const holding = new Set(held.map(paperOf));
  const here = new Map(rows.map((row) => [paperOf(row), row]));
  const scores = JSON.parse(find("#view", page).dataset.scores);
  held.forEach((row) => {
    row.classList.toggle("fallen", scores[paperOf(row)] < cutoff && !row.matches(".rated"));
    if (paperOf(row) in scores) showScore(row, scores[paperOf(row)]);
  });
  const below = find("#view .below");
  const top = find("#to-rate").getBoundingClientRect().top;
  const reading = below?.open ? all(".paper:not([hidden])", below).filter((row) => { const box = row.getBoundingClientRect(); return box.bottom > top && box.top < edge; }) : [];
  const anchor = reading[0];      // in the list below the cutoff, which must not shift when the one above it grows
  const before = anchor?.getBoundingClientRect().top;
  list.replaceChildren(...held, ...fresh.filter((row) => !holding.has(paperOf(row))).map((row) => {
    const old = here.get(paperOf(row));
    return old && !old.hidden ? renewed(old, row) : document.importNode(row, true);
  }));
  find("#view .rest")?.remove();
  if (find("#view .rest", page)) list.after(document.importNode(find("#view .rest", page), true));
  if (!below?.open) {
    below?.remove();
    const next = find("#view .below", page);
    if (next) find("#view").append(document.importNode(next, true));
  } else all(".paper", below).forEach((row) => { if (now.has(paperOf(row)) && !reading.includes(row)) row.remove(); });
  if (anchor) for (const box of [find("#to-rate"), document.scrollingElement]) box.scrollTop += anchor.getBoundingClientRect().top - before;
  showAround(page);
}
function showScore(row, score) {
  const badge = find(".score", row);
  if (!badge) return;         // in a tab that follows authors
  badge.textContent = score;
  badge.style.setProperty("--score", score);
}
// A row that stays on the page, with the score of the page just fetched
function renewed(row, fresh) {
  showScore(row, find(".score", fresh)?.textContent.trim());
  row.classList.remove("fallen");
  return row;
}
// The picks or rejects, the statistics and the numbers on the tabs. A pick you are reading stays open.
function showAround(page) {
  const side = document.importNode(find("#side", page), true);
  all("#side .paper").filter(isOpen).forEach((row) => find(`[data-paper="${paperOf(row)}"]`, side)?.replaceWith(row));
  find("#side").replaceWith(side);
  find("#scanned").textContent = find("#scanned", page).textContent;
  find(".stats").hidden = find(".stats", page).hidden;
  find("#split").className = find("#split", page).className;         // a tab that follows authors has one side
  showStats(find("#stats-panel", page));
  all(".split .paper").filter(isOpen).forEach((row) => fillTabs(row).catch(() => {}));
  drawCounts(Object.fromEntries(all("#feed-tabs a", page).map((link) => [link.dataset.tab, find(".badge", link).textContent])));
}
// Put a newly fetched page in place, keeping the rows already here, so that what you opened stays open and rows glide.
function rearrange(page) {
  const old = find("#view");
  const view = document.importNode(find("#view", page), true);
  const top = (row) => row.getBoundingClientRect().top;
  const near = (row) => row.offsetParent && top(row) < innerHeight + 300 && top(row) > -300;
  const scrolls = [...all(".pane"), document.scrollingElement].map((box) => [box, box.scrollTop]);
  const focused = document.activeElement;
  const here = new Map();
  for (const row of all(".paper:not([hidden])", old)) here.set(paperOf(row), [...(here.get(paperOf(row)) || []), row]);
  const before = new Map([...here.values()].flat().filter(near).map((row) => [row, top(row)]));
  for (const fresh of all(".paper", view)) {
    const row = here.get(paperOf(fresh))?.shift();
    if (!row || Boolean(row.closest(".skipped")) !== Boolean(fresh.closest(".skipped"))) continue;      // the new row has the other button
    renewed(row, fresh);
    fresh.replaceWith(row);
  }
  const below = find(".below", view);
  if (below && find(".below", old)) below.open = find(".below", old).open;
  old.replaceWith(view);
  showAround(page);
  scrolls.forEach(([box, at]) => { box.scrollTop = at; });
  if (view.contains(focused)) focused.focus({ preventScroll: true });
  if (quick.matches) return;
  for (const row of all(".paper", view).filter(near)) {
    const shift = before.get(row) - top(row);
    if (Number.isNaN(shift)) row.animate([{ opacity: 0 }, { opacity: 1 }], { duration: 280, easing: "ease-out" });
    else if (shift) row.animate([{ transform: `translateY(${shift}px)` }, { transform: "none" }], { duration: 280, easing: "ease-out" });
  }
}
function drawCounts(counts) {
  for (const [tab, count] of Object.entries(counts)) {
    const link = find(`a[data-tab="${tab}"]`, feedTabs);
    if (link) find(".badge", link).textContent = count || "";
  }
  placePills({ glide: false });
}
async function showCounts() {
  const response = await fetch(feedUrl("/counts"));
  if (response.ok) drawCounts(await response.json());
}
// The controls stay in place, so that the arrows of the cutoff keep working while the figures follow.
function showStats(fresh) {
  const panel = find("#stats-panel"), input = find("#cutoff");
  panel.firstElementChild.style.cssText = fresh.firstElementChild.style.cssText;
  find(".figures", panel).replaceWith(document.importNode(find(".figures", fresh), true));
  const moved = find(".cutoff-now", panel).dataset.tab !== find(".cutoff-now", fresh).dataset.tab;
  if (moved) find(".cutoff-now", panel).dataset.tab = find(".cutoff-now", fresh).dataset.tab;
  if (moved || document.activeElement !== input) input.value = find("#cutoff", fresh).getAttribute("value");
  for (const name of ["disabled", "title"]) find("#auto-cutoff")[name] = find("#auto-cutoff", fresh)[name];
}
async function setCutoff(cutoff) {
  const { tab } = find(".cutoff-now").dataset;
  const answer = await post("/cutoff", { tab, cutoff });
  if (cutoff === "auto") find("#cutoff").value = answer.cutoff;
  if (tab === currentTab().dataset.tab) await catchUp();
}
if (feedTabs) {
  let typing;
  find("#stats-panel").addEventListener("input", (event) => {
    clearTimeout(typing);
    if (event.target.value && event.target.validity.valid) typing = setTimeout(() => attempt(() => setCutoff(Number(event.target.value))), 350);
  });
  // It shows only while pointed at, also after a click in it
  find(".stats").addEventListener("pointerleave", (event) => { if (event.pointerType === "mouse" && event.currentTarget.contains(document.activeElement)) document.activeElement.blur(); });
}
const isOpen = (row) => Boolean(find(".more:not([hidden])", row));
// Below an opened abstract, on every page: the paper's score in each tab, and the buttons to rate it there
async function fillTabs(row) {
  const box = find(".in-tabs", row);
  if (!box) return;
  const response = await fetch(`/paper/${paperOf(row)}`);
  if (!response.ok) throw new Error(`The app answered with an error (${response.status}).`);
  const fresh = new DOMParser().parseFromString(await response.text(), "text/html");
  const lines = all("li", fresh);
  if (all("li", box).length !== lines.length) { box.replaceChildren(document.importNode(find(".per-tab", fresh), true)); return; }
  all("li", box).forEach((line, i) => [".number", ".closest"].forEach((part) => { if (find(part, line)) find(part, line).textContent = find(part, lines[i]).textContent; }));      // keeps the focus
}
async function setRating(id, tab, rating) {        // 1, -1, "skip", or 0 for none of them
  await (rating === "skip" ? post("/skip", { paper: id, tab, skipped: true }) : post("/rate", { paper: id, tab, rating }));
  all(`[data-paper="${id}"] .rating`).filter((other) => other.dataset.tab === tab)
    .forEach((other) => all("button", other).forEach((each) => press(each, each.dataset.rating === String(rating))));
  markRated(id, tab, rating);
  all(`#rating-list > [data-paper="${id}"]`).forEach((row) => redraw(row, tab, rating === "skip" ? 0 : rating));
}
// The tabs a paper was rated in, on every card of it. The page is sent with them: see rated_in in macros.html.
function markRated(id, tab, rating) {
  const { name, color } = TABS.find((each) => each.id === tab);
  for (const box of all(`[data-paper="${id}"] .rated-in`)) {
    find(`[data-tab="${tab}"]`, box)?.remove();
    if (rating !== 1 && rating !== -1) continue;
    const mark = document.createElement("span");
    mark.dataset.tab = tab;
    mark.title = `${rating > 0 ? "Picked" : "Rejected"} in ${name}`;
    mark.style.setProperty("--c", `var(--tab-${color})`);
    mark.innerHTML = rating > 0 ? '<i class="dot"></i>' : icon("reject");
    mark.append(name);
    const later = TABS.slice(TABS.findIndex((each) => each.id === tab) + 1).map((each) => find(`[data-tab="${each.id}"]`, box)).find(Boolean);
    box.insertBefore(mark, later || null);
  }
}
async function rate(button) {
  const group = button.closest(".rating"), { tab } = group.dataset, id = paperOf(button);
  const read = (each) => (each?.dataset.rating === "skip" ? "skip" : Number(each?.dataset.rating || 0));
  const before = read(find('[aria-pressed="true"]', group));
  const rating = pressed(button) ? 0 : read(button);
  await setRating(id, tab, rating);
  if (!feedTabs) { undos.push(() => setRating(id, tab, before)); return; }
  const here = tab === currentTab().dataset.tab;
  if (here) settle(id, Boolean(rating), rating === 1 || Boolean(button.closest(".per-tab")));
  undos.push(async () => { await setRating(id, tab, before); if (here) settle(id, Boolean(before)); });
  await look();
}
// Puts a paper you dealt with away, or brings it back. One you picked with its abstract open waits, and so does one you
// rated or skipped in the list of tabs below its abstract, so that you can go on to its other tabs, until you close it or turn to another paper (leaveOthers). A wildcard is listed twice.
function settle(id, done, wait = false) {
  if (find("#view.by-author")) { shelve(id, done); return; }
  leaveOthers(id);
  for (const row of all(`#view [data-paper="${id}"]`)) {
    row.classList.toggle("rated", done);
    if (!done) row.hidden = false; else if (!wait || !isOpen(row)) foldAway(row);
  }
}
// In a tab that follows authors, a paper you skip goes to the closed list at the bottom, and back when you change your mind.
// This happens at once; the page that look() fetches then puts it in its right place by date.
function shelve(id, skipped) {
  const row = find(`#view [data-paper="${id}"]`), view = find("#view");
  if (!row || Boolean(row.closest(".skipped")) === skipped) return;
  const rows = all(".paper", view), before = new Map(rows.filter((each) => each.offsetParent).map((each) => [each, each.getBoundingClientRect().top]));
  if (!find(".skipped", view)) view.insertAdjacentHTML("beforeend", '<details class="below skipped"><summary></summary><ol class="papers"></ol></details>');
  if (!find(".above", view)) { find(".empty", view)?.remove(); find(".skipped", view).insertAdjacentHTML("beforebegin", '<ol class="papers above"></ol>'); }
  const list = find(".skipped", view), button = find(".actions .skip", row);
  find(skipped ? ".skipped > .papers" : ".above", view).prepend(row);
  button.title = button.ariaLabel = skipped ? "Put it back" : "Seen: move it to the bottom";
  button.innerHTML = icon(skipped ? "back" : "cross");
  const count = all(".paper", list).length;
  find("summary", list).textContent = `${count.toLocaleString("en")} seen`;
  if (!count) list.remove();
  if (quick.matches) return;
  for (const [each, top] of before) {
    const shift = top - each.getBoundingClientRect().top;
    if (each !== row && each.offsetParent && shift) each.animate([{ transform: `translateY(${shift}px)` }, { transform: "none" }], { duration: 220, easing: "ease-in-out" });
  }
  if (row.offsetParent) row.animate([{ opacity: 0 }, { opacity: 1 }], { duration: 280, easing: "ease-out" });
}
function leaveOthers(id) { all("#view .rated:not([hidden])").filter((row) => paperOf(row) !== id).forEach(foldAway); }
function foldAway(row) {
  if (row.matches(".leaving")) return;
  row.classList.add("leaving");
  const folding = row.animate([{ height: `${row.offsetHeight}px`, opacity: 1 }, { height: 0, opacity: 0, paddingBlock: 0 }], { duration: quick.matches ? 1 : 220, easing: "ease-in-out" });
  folding.onfinish = () => { row.classList.remove("leaving"); row.hidden = row.matches(".rated"); };       // not if it was undone meanwhile
}
async function unrate(button) {
  const id = paperOf(button);
  const { tab } = currentTab().dataset, before = find("[name=side]").value === "rejects" ? -1 : 1;
  await setRating(id, tab, 0);
  undos.push(async () => { await setRating(id, tab, before); settle(id, true); });
  await look();
}
// There is no message after a rating, so Cmd+Z or Ctrl+Z takes back the last one, as often as you like.
const undos = [];       // how to take back each rating in this tab, the latest last
addEventListener("keydown", (event) => {
  if (event.key !== "z" || !(event.metaKey || event.ctrlKey) || event.shiftKey || event.target.closest("input, textarea, dialog") || !undos.length) return;
  event.preventDefault();
  attempt(async () => { await undos.pop()(); if (feedTabs) await look(); });
});

// A divide between two parts of the page: drag, arrow keys, or double-click to reset
function resizable(divide, name, usual, least, most) {
  if (!divide) return;
  const box = divide.parentElement;
  const set = (percent, keep = true) => {
    const value = Math.min(most, Math.max(least, percent));
    box.style.setProperty("--split", `${value}%`);
    divide.setAttribute("aria-valuenow", Math.round(value));
    if (keep) try { localStorage.setItem(name, value); } catch {}
  };
  let stored = 0;
  try { stored = Number(localStorage.getItem(name)); } catch {}
  set(stored || usual, false);
  divide.addEventListener("pointerdown", (event) => {
    event.preventDefault();
    divide.focus({ preventScroll: true });
    divide.setPointerCapture(event.pointerId);
    divide.classList.add("moving");
    document.body.classList.add("resizing");
  });
  divide.addEventListener("pointermove", (event) => {
    if (!divide.hasPointerCapture(event.pointerId)) return;
    const area = box.getBoundingClientRect();
    set(((event.clientX - divide.offsetWidth / 2 - area.left) / area.width) * 100);
  });
  divide.addEventListener("lostpointercapture", () => { divide.classList.remove("moving"); document.body.classList.remove("resizing"); });
  divide.addEventListener("dblclick", () => set(usual));
  divide.addEventListener("keydown", (event) => {
    const step = { ArrowLeft: -3, ArrowRight: 3 }[event.key];
    if (step) { event.preventDefault(); set(Number(divide.getAttribute("aria-valuenow")) + step); }
  });
}
resizable(find("#divide"), "split", 64, 25, 80);
resizable(find("#tab-divide"), "tab-split", 65, 15, 85);

// ---------- ratings ----------

const ratingsOf = (row) => JSON.parse(row.dataset.ratings);
function drawChips(row) {
  const ratings = ratingsOf(row);
  const topical = TABS.filter((tab) => !tab.authors);
  const nowhere = topical.length > 1 && topical.every((tab) => ratings[tab.id] === -1);
  const chips = nowhere ? [Object.assign(document.createElement("button"), { className: "chip rejected", innerHTML: `${icon("reject")}All tabs`, title: "Rejected in every tab. Click to change" })]
    : TABS.filter((tab) => ratings[tab.id]).map((tab) => {
    const chip = document.createElement("button");
    chip.className = `chip${ratings[tab.id] < 0 ? " rejected" : ""}`;
    chip.style.setProperty("--c", `var(--tab-${tab.color})`);
    chip.innerHTML = ratings[tab.id] < 0 ? icon("reject") : '<i class="dot"></i>';
    chip.append(tab.name);
    chip.title = ratings[tab.id] < 0 ? `Rejected in ${tab.name}. Click to change` : `Picked in ${tab.name}. Click to change`;
    return chip;
  });
  const add = document.createElement("button");
  add.className = "chip add";
  add.innerHTML = icon("plus");
  add.setAttribute("aria-label", "Change tabs");
  add.title = "Change tabs";
  find(".chips", row).replaceChildren(...chips, add);
}
all("#rating-list > .paper").forEach(drawChips);
function redraw(row, tab, rating) {
  const before = ratingsOf(row), after = { ...before };
  if (rating) after[tab] = rating; else delete after[tab];
  row.dataset.ratings = JSON.stringify(after);
  drawTally(before, after);
  drawChips(row);
}

const assigner = find("#assign");
const paperShown = () => assigner && find("article:not([hidden])", assigner);

// Picks per tab. Choosing a tab while assigning counts at once, before moving to the next paper.
const tally = Object.fromEntries(all(".strip .tally, .choices .tally").map((mark) => [mark.dataset.tab, Number(mark.textContent)]));
function drawTally(before = {}, after = {}) {
  for (const { id } of TABS) if (id in tally) tally[id] += (after[id] === 1) - (before[id] === 1);
  const saved = paperShown() ? ratingsOf(paperShown()) : {};
  all(".tally").forEach((mark) => {
    const choice = mark.closest(".choose");
    const change = choice ? pressed(choice) - (saved[mark.dataset.tab] === 1) : 0;
    mark.textContent = tally[mark.dataset.tab] + change;
  });
  if (find("#rating-tabs")) placePill(find("#rating-tabs"), { glide: false });
}

// Show a newly assigned paper in the list below without losing your place.
async function refreshRatings() {
  const response = await fetch("/ratings");
  const page = new DOMParser().parseFromString(await response.text(), "text/html");
  if (!find("#rating-list") || !find("#rating-list", page)) return;
  find("#rating-list").replaceWith(document.adoptNode(find("#rating-list", page)));
  all("#rating-list > .paper").forEach(drawChips);
  filterRatings();
}

let menuRow = null;
let menuGap = 0;
function openMenu(chip) {
  const menu = find("#tab-menu");
  menuRow = chip.closest(".paper");
  const ratings = ratingsOf(menuRow);
  menu.replaceChildren(...TABS.filter((tab) => !tab.authors).map((tab) => {
    const line = document.createElement("div");
    line.className = "menu-row";
    line.style.setProperty("--c", `var(--tab-${tab.color})`);
    line.innerHTML = `<i class="dot"></i><span></span><span class="rating"><button class="round pick" data-rating="1">${icon("pick")}</button><button class="round reject" data-rating="-1">${icon("reject")}</button></span>`;
    find("span", line).textContent = tab.name;
    line.addEventListener("click", (event) => { if (!event.target.closest(".rating")) find(".pick", line).click(); });    // the name works like +
    all("button", line).forEach((button) => {
      const rating = Number(button.dataset.rating);
      const words = `${rating > 0 ? "Pick" : "Reject"} in ${tab.name}`;
      button.title = words;
      button.setAttribute("aria-label", words);
      press(button, ratings[tab.id] === rating);
      button.addEventListener("click", () => attempt(async () => {
        const next = pressed(button) ? 0 : rating;
        await setRating(paperOf(menuRow), tab.id, next);
        all("button", line).forEach((each) => press(each, Number(each.dataset.rating) === next));
      }));
    });
    return line;
  }));
  const box = chip.getBoundingClientRect();
  menu.showPopover();
  menu.style.left = `${Math.max(8, Math.min(box.left, innerWidth - menu.offsetWidth - 8))}px`;
  const top = box.bottom + menu.offsetHeight + 12 > innerHeight ? Math.max(8, box.top - menu.offsetHeight - 6) : box.bottom + 6;
  menuGap = top - menuRow.getBoundingClientRect().top;
  menu.style.top = `${top}px`;
  find("button", menu)?.focus({ preventScroll: true });
}
addEventListener("scroll", () => {       // the menu moves with its paper
  if (find("#tab-menu:popover-open")) find("#tab-menu").style.top = `${menuRow.getBoundingClientRect().top + menuGap}px`;
}, { passive: true });

async function clearRatings(button) {
  const row = button.closest(".paper");
  const ratings = ratingsOf(row);
  await post("/rate", { paper: paperOf(row), tab: "*", rating: 0 });
  row.dataset.ratings = "{}";
  drawTally(ratings, {});
  filterRatings();
  toast("Ratings cleared", "Undo", async () => {
    for (const [tab, rating] of Object.entries(ratings)) await post("/rate", { paper: paperOf(row), tab, rating });
    row.dataset.ratings = JSON.stringify(ratings);
    drawTally({}, ratings);
    filterRatings();
  });
}
function filterRatings() {
  const words = find("#rating-search").value.toLowerCase().split(/\s+/).filter(Boolean);
  const tab = currentIn(find("#rating-tabs")).dataset.tab;
  const rows = all("#rating-list > .paper");
  rows.forEach((row) => {
    const ratings = ratingsOf(row);
    const text = `${find(".title", row).textContent} ${find(".meta", row).textContent}`.toLowerCase();
    row.hidden = !((tab ? ratings[tab] : Object.keys(ratings).length) && words.every((word) => text.includes(word)));
  });
  find("#no-ratings").hidden = rows.some((row) => !row.hidden);
}
find("#rating-search")?.addEventListener("input", filterRatings);
// Latest pick first: in a tab by when it became a pick there, under All as the page was sent
const allRated = all("#rating-list > .paper");
function showRatingsIn(button) {
  choose(button.parentElement, button);
  const { tab } = button.dataset;
  const turn = new Map(allRated.map((row) => [row, JSON.parse(row.dataset.turns)[tab] || 0]));
  find("#rating-list").append(...(tab ? [...allRated].sort((a, b) => turn.get(b) - turn.get(a)) : allRated));
  filterRatings();
}

// Assigning imported papers, one at a time
const chosen = () => all(".choose", assigner).filter(pressed).map((button) => button.dataset.tab);
function nameNext() {
  const before = Object.values(ratingsOf(paperShown()));
  find("#next").textContent = chosen().length || (before.length && !before.includes(1)) ? "Next" : before.includes(1) ? "Remove" : "Discard";
}
// Bring up a paper, with the tabs it is already in selected.
function showPaper(article) {
  all("article", assigner).forEach((other) => { other.hidden = other !== article; });
  const ratings = ratingsOf(article);
  all(".choose", assigner).forEach((button) => press(button, ratings[button.dataset.tab] === 1));
  nameNext();
  drawTally();
}
if (assigner) showPaper(paperShown());
const namesOf = (ids) => (ids.length > 2 ? `${ids.length} tabs` : TABS.filter((tab) => ids.includes(tab.id)).map((tab) => tab.name).join(" and "));
function assignOutcome(before, tabs) {
  const added = tabs.filter((tab) => before[tab] !== 1);
  const removed = Object.keys(before).filter((tab) => before[tab] === 1 && !tabs.includes(tab));
  if (added.length && removed.length) return `Added to ${namesOf(added)}, removed from ${namesOf(removed)}`;
  if (added.length) return `Added to ${namesOf(added)}`;
  if (removed.length) return `Removed from ${namesOf(removed)}`;
  return Object.keys(before).length ? "Already assigned, nothing changed" : "Discarded";
}
async function assignNext() {
  const article = paperShown();
  if (!article || assigner.busy) return;
  assigner.busy = true;
  try {
    const tabs = chosen();
    const before = ratingsOf(article);
    const outcome = assignOutcome(before, tabs);
    const { ratings } = await post("/ratings/assign", { paper: paperOf(article), tabs });
    const after = { ...Object.fromEntries(Object.entries(before).filter(([, rating]) => rating < 0)), ...Object.fromEntries(tabs.map((tab) => [tab, 1])) };
    article.dataset.ratings = JSON.stringify(after);
    const left = find("#left");
    left.textContent = Number(left.textContent) - 1;
    drawTally(before, after);
    refreshRatings();
    const next = article.nextElementSibling;
    if (!next?.matches("article")) { location.reload(); return; }
    showPaper(next);
    toast(outcome, "Undo", async () => {
      const { collection, added } = article.dataset;
      await post("/ratings/assign", { paper: paperOf(article), undo: { collection, added, ratings } });
      article.dataset.ratings = JSON.stringify(before);
      left.textContent = Number(left.textContent) + 1;
      drawTally(after, before);
      showPaper(article);
      refreshRatings();
    });
  } finally { assigner.busy = false; }
}
if (assigner) addEventListener("keydown", (event) => {
  if (event.target.closest("input, textarea, select, button, dialog, summary") && event.key === "Enter") return;
  if (event.target.closest("input, textarea, select, dialog") || event.metaKey || event.ctrlKey || event.altKey) return;
  const button = all(".choose", assigner)[Number(event.key) - 1];
  if (button && /^[1-9]$/.test(event.key)) button.click();
  else if (event.key === "Enter") { event.preventDefault(); attempt(assignNext); }
});

async function loadZotero(button) {
  button.disabled = true;
  try {
    const result = await (await fetch("/zotero/collections")).json();
    find("#zotero-problem").textContent = result.error || "";
    if (result.error) return;
    find(".collections").replaceChildren(...[{ key: "", name: "Whole library" }, ...result.collections].map((collection) => {
      const label = document.createElement("label");
      const input = Object.assign(document.createElement("input"), { type: "checkbox", name: "collection", value: `${collection.key}|${collection.name}` });
      label.className = "switch";
      label.append(input, document.createElement("i"), collection.name);
      return label;
    }));
    find("#import-zotero").hidden = false;
    button.hidden = true;
  } finally { button.disabled = false; }
}

// Saved papers: choose a collection, and the paper goes there
async function openCollections(button) {
  const menu = find("#zotero-menu");
  const id = paperOf(button);
  button.disabled = true;
  let result;
  try { result = await (await fetch("/zotero/collections")).json(); } finally { button.disabled = false; }
  if (result.error) { toast(result.error); return; }
  let last = "";
  try { last = localStorage.getItem("zotero") || ""; } catch {}
  const places = [{ key: "", name: "My Library, no collection" }, ...result.collections];
  places.sort((a, b) => (b.key === last) - (a.key === last));          // the one used last comes first
  const search = Object.assign(document.createElement("input"), { type: "search", placeholder: "Find a collection" });
  search.setAttribute("aria-label", "Find a collection");
  const lines = places.map((place) => {
    const line = Object.assign(document.createElement("button"), { type: "button", className: "menu-choice", textContent: place.name });
    line.addEventListener("click", () => { menu.hidePopover(); attempt(() => addToZotero(button, id, place)); });
    return line;
  });
  search.addEventListener("input", () => lines.forEach((line) => { line.hidden = !line.textContent.toLowerCase().includes(search.value.toLowerCase()); }));
  search.addEventListener("keydown", (event) => { if (event.key === "Enter") lines.find((line) => !line.hidden)?.click(); });
  const list = Object.assign(document.createElement("div"), { className: "menu-list" });
  list.append(...lines);
  menu.replaceChildren(...(places.length > 8 ? [search] : []), list);
  menu.showPopover();
  const box = button.getBoundingClientRect();
  menu.style.left = `${Math.max(8, Math.min(box.right - menu.offsetWidth, innerWidth - menu.offsetWidth - 8))}px`;
  menu.style.top = `${box.bottom + menu.offsetHeight + 12 > innerHeight ? Math.max(8, box.top - menu.offsetHeight - 6) : box.bottom + 6}px`;
  find("input, button", menu).focus({ preventScroll: true });
}
function showInZotero(button) {
  button.classList.add("added");
  button.textContent = "In Zotero";
  button.title = "Add to another collection";
}
async function findInZotero() {         // some saved papers may be there already
  const { found } = await post("/zotero/find", {});
  for (const id of found) {
    all(`.paper[data-paper="${id}"] .to-zotero`).forEach(showInZotero);
  }
}
if (find(".to-zotero:not(.added)")) findInZotero().catch(() => {});
async function addToZotero(button, id, place) {
  const label = button.textContent;
  button.disabled = true;
  button.textContent = "Adding";
  let added = false;
  const asking = setTimeout(() => toast("Zotero may be asking for permission. Choose Always Allow there"), 2500);
  try {
    const result = await post("/zotero/add", { paper: id, collection: place.key });
    if (result.error) { toast(result.error); return; }
    try { localStorage.setItem("zotero", place.key); } catch {}
    const where = place.key ? place.name : "My Library";
    toast(result.already ? `Already in ${where}` : `Added to ${where}`);
    added = true;
  } finally {
    clearTimeout(asking);
    button.disabled = false;
    if (added) all(`.paper[data-paper="${id}"] .to-zotero`).forEach(showInZotero);       // it may be listed under several tabs
    else button.textContent = label;
  }
}
addEventListener("scroll", () => find("#zotero-menu:popover-open")?.hidePopover(), { passive: true });

// ---------- settings ----------

function showPanel(strip, name) {
  const buttons = all(":scope > button", strip);
  const target = buttons.find((button) => button.dataset.panel === name) || buttons[0];
  choose(strip, target);
  buttons.forEach((button) => { find(`#panel-${button.dataset.panel}`).hidden = button !== target; });
}
all("[data-panels]").forEach((strip) => showPanel(strip, strip.id === "settings-tabs" ? location.hash.slice(1) : ""));

const settings = find("#settings");
// Every change is saved: text when you leave the field or press Enter, everything else at once. One save runs at a time, and
// each sends the whole form. The version in it lets the app refuse a page that no longer shows what is stored.
let dirty = false;
let saving = null;
let saveSoon;
function changed() {
  dirty = true;
  clearTimeout(saveSoon);
  saveSoon = setTimeout(saveSettings, 100);
}
async function saveSettings({ leaving = false } = {}) {
  clearTimeout(saveSoon);
  while (saving && !leaving) await saving;
  if (!dirty) return true;
  dirty = false;
  const body = new URLSearchParams(new FormData(settings));
  if (saving) body.delete("version");        // leaving while another save runs, which is about to change it
  saving = sendSettings(body, leaving);
  const done = await saving;
  saving = null;
  return done;
}
async function sendSettings(body, leaving) {
  const state = find("#save-state");
  try {
    const response = await fetch("/settings", { method: "POST", body, keepalive: leaving });
    const result = response.headers.get("Content-Type")?.includes("json") ? await response.json() : {};
    if (response.status === 409) { state.textContent = "Not saved"; toast(result.error, "Reload", () => location.reload()); return false; }
    if (!response.ok) throw new Error(`The app answered with an error (${response.status}).`);
    find("[name=version]", settings).value = result.version;
    all(".tab-card").forEach((card) => {
      const color = result.colors[find("[name=tab_id]", card).value];
      if (color === undefined) return;
      find("[name=tab_color]", card).value = color;
      card.style.setProperty("--c", `var(--tab-${color})`);
    });
    state.textContent = "Saved";
    find("#rerank").classList.toggle("due", result.stale);
    if (result.fetch) toast("An update collects the papers this adds", "Update", () => startUpdate());
    return true;
  } catch (error) {
    dirty = true;
    state.textContent = "Not saved";
    if (!leaving) toast(`Your last change was not saved. ${error.message}`, "Try again", () => saveSettings());
    return false;
  }
}
// The page chooses a new tab's ID, so that saving twice does not make two tabs
const nameCards = () => all(".tab-card [name=tab_id]").filter((field) => !field.value).forEach((field) => { field.value = crypto.randomUUID().slice(0, 8); });
if (settings) {
  const mine = (field) => !field.matches("#journal-name, .entry, .entry-author");      // not a box to search or add with
  nameCards();
  addEventListener("hashchange", () => showPanel(find("#settings-tabs"), location.hash.slice(1)));        // the update time in the header links straight to Sources
  settings.addEventListener("submit", (event) => event.preventDefault());
  settings.addEventListener("input", (event) => { if (mine(event.target)) { dirty = true; find("#save-state").textContent = ""; } });
  settings.addEventListener("change", (event) => { if (mine(event.target)) changed(); });
  settings.addEventListener("keydown", (event) => {
    if (event.key !== "Enter" || !event.target.matches("input")) return;
    event.preventDefault();         // Enter adds a term or searches; it never submits the whole form
    if (mine(event.target)) changed();
    if (event.target.id === "journal-name") attempt(searchJournals);
    if (event.target.matches(".entry")) addToken(event.target);
    if (event.target.matches(".entry-author")) attempt(() => searchAuthors(event.target));
  });
  // An empty cutoff shows the one it follows. The arrows, on the keyboard or in the field, count from there and not from 0.
  const fill = (input) => { if (input.matches?.("[type=number]") && !input.value && Number(input.placeholder)) input.value = input.placeholder; };
  settings.addEventListener("keydown", (event) => { if (["ArrowUp", "ArrowDown"].includes(event.key)) fill(event.target); });
  settings.addEventListener("pointerdown", (event) => { if (event.offsetX > event.target.clientWidth - 26) fill(event.target); });
  addEventListener("pagehide", () => { all(".entry").forEach(addToken); saveSettings({ leaving: true }); });
  for (const cards of all(".tab-cards")) sortable(cards, { items: ".tab-card", handle: ".grip", axis: "y", done: changed });
}

// Filter terms: each becomes a removable token, kept in a hidden field one per line
const tokenValues = (box) => find("[type=hidden]", box).value.split("\n").filter(Boolean);
function drawTokens(box, values) {
  find("[type=hidden]", box).value = values.join("\n");
  all(".token", box).forEach((token) => token.remove());
  find(".entry", box).before(...values.map((value) => Object.assign(document.createElement("button"),
    { type: "button", className: "token", textContent: value, title: "Click to remove" })));
}
function addToken(entry) {
  const box = entry.closest(".tokens");
  const added = entry.value.split(",").map((value) => value.trim()).filter(Boolean);
  if (!added.length) return;
  drawTokens(box, [...new Set([...tokenValues(box), ...added])]);
  entry.value = "";
  changed();
}
all(".tokens").forEach((box) => drawTokens(box, tokenValues(box)));
document.addEventListener("input", (event) => {         // a comma finishes a term; anything after it stays to be typed
  if (!event.target.matches?.(".entry")) return;
  event.target.value = event.target.value.trimStart();
  if (!event.target.value.includes(",")) return;
  const parts = event.target.value.split(",");
  const rest = parts.pop().trimStart();
  event.target.value = parts.join(",");
  addToken(event.target);
  event.target.value = rest;
});
document.addEventListener("focusout", (event) => { if (event.target.matches?.(".entry")) addToken(event.target); });
document.addEventListener("keydown", (event) => {
  if (!event.target.matches?.(".entry") || event.key !== "Backspace" || event.target.value) return;
  const box = event.target.closest(".tokens");
  drawTokens(box, tokenValues(box).slice(0, -1));
  changed();
});

// A tab that follows authors: the people are kept in a hidden field, as JSON
const authorsOf = (card) => JSON.parse(find("[name=tab_authors]", card).value);
function drawAuthors(card, authors) {
  find("[name=tab_authors]", card).value = JSON.stringify(authors);
  find(".authors", card).replaceChildren(...authors.map((author) => {
    const item = document.createElement("li");
    const button = Object.assign(document.createElement("button"), { type: "button", innerHTML: icon("cross") });
    button.setAttribute("aria-label", `Remove ${author.name}`);
    button.addEventListener("click", () => { drawAuthors(card, authorsOf(card).filter((other) => other.id !== author.id)); changed(); });
    item.append(author.name, button);
    return item;
  }));
}
all(".tab-card").filter((card) => find(".authors", card)).forEach((card) => drawAuthors(card, authorsOf(card)));
async function searchAuthors(inside) {
  const card = inside.closest(".tab-card"), box = find(".found-authors", card), query = find(".entry-author", card).value.trim();
  if (!query) return;
  box.textContent = "Searching";
  const result = await (await fetch(`/authors/search?q=${encodeURIComponent(query)}`)).json();
  if (result.error || !result.authors.length) { box.textContent = result.error || "Nobody found by that name."; return; }
  box.replaceChildren(...result.authors.map((author) => {
    const line = document.createElement("li"), button = Object.assign(document.createElement("button"), { type: "button" });
    button.append(Object.assign(document.createElement("b"), { textContent: author.name }), Object.assign(document.createElement("span"), { textContent: author.about }));
    button.addEventListener("click", () => {
      const others = authorsOf(card).filter((other) => other.id !== author.id);
      drawAuthors(card, [...others, { id: author.id, name: author.name }]);
      line.remove();
      changed();
    });
    line.append(button);
    return line;
  }));
}

function journalChip(journal, name, action) {
  const item = document.createElement("li");
  const button = Object.assign(document.createElement("button"), { type: "button", innerHTML: icon(action ? "plus" : "cross") });
  button.setAttribute("aria-label", `${name} ${journal.name}`);
  if (action) button.addEventListener("click", () => attempt(action));
  else { button.className = "remove"; button.dataset.issn = journal.issns[0]; }
  item.append(journal.name, button);
  return item;
}
const showJournals = ({ journals }) => find("#journals").replaceChildren(...journals.map((journal) => journalChip(journal, "Remove")));
async function searchJournals() {
  const box = find("#journal-results");
  const query = find("#journal-name").value.trim();
  if (!query) return;
  box.textContent = "Searching";
  const result = await (await fetch(`/journals/search?q=${encodeURIComponent(query)}`)).json();
  if (result.error || !result.journals.length) { box.textContent = result.error || "No journal found by that name."; return; }
  box.replaceChildren(...result.journals.map((journal) => {
    const chip = journalChip(journal, "Add", async () => { showJournals(await post("/journals", { add: [journal] })); chip.remove(); });
    chip.title = journal.publisher;
    return chip;
  }));
}

// ---------- Seek: papers that match what you type ----------

const seek = find("#seek");
if (seek) {
  const input = find("[name=reference]", seek), box = find("#suggestions");
  const choices = () => all("button", box), chosen = () => find("[aria-selected=true]", box);
  let wait, asked = 0;
  const show = (visible) => {
    box.hidden = !visible;
    input.setAttribute("aria-expanded", String(visible));
    if (!visible) { chosen()?.removeAttribute("aria-selected"); input.removeAttribute("aria-activedescendant"); }
  };
  const choose = (button) => {
    chosen()?.removeAttribute("aria-selected");
    if (!button) { input.removeAttribute("aria-activedescendant"); return; }
    button.setAttribute("aria-selected", "true");
    input.setAttribute("aria-activedescendant", button.id);
    button.scrollIntoView({ block: "nearest" });
  };
  const suggest = async () => {
    const query = input.value.trim(), turn = ++asked;
    if (query.length < 2) { show(false); return; }
    const response = await fetch(`/seek/suggest?q=${encodeURIComponent(query)}`);
    if (!response.ok) return;
    const text = await response.text();
    if (turn !== asked) return;             // a later letter has been typed since
    box.innerHTML = text;
    show(choices().length > 0 && seek.contains(document.activeElement));
  };
  input.addEventListener("input", () => { clearTimeout(wait); wait = setTimeout(() => suggest().catch(() => {}), 120); });
  input.addEventListener("click", () => { if (choices().length) show(true); });
  input.addEventListener("keydown", (event) => {
    if (event.key === "Escape") { show(false); return; }
    if (event.key === "Enter" && !box.hidden && chosen()) { event.preventDefault(); chosen().click(); return; }
    if (!["ArrowDown", "ArrowUp"].includes(event.key) || !choices().length) return;
    event.preventDefault();
    show(true);
    const list = choices(), at = list.indexOf(chosen()), down = event.key === "ArrowDown";
    choose(list[at < 0 ? (down ? 0 : list.length - 1) : at + (down ? 1 : -1)]);       // past either end: back to what you typed
  });
  box.addEventListener("pointerdown", (event) => event.preventDefault());               // keeps the focus, and so the list, until the click
  seek.addEventListener("focusout", (event) => { if (!seek.contains(event.relatedTarget)) show(false); });
  seek.addEventListener("submit", () => { clearTimeout(wait); asked++; show(false); });
}

// ---------- updates ----------

async function startUpdate(options) {
  await post("/update", options);
  find("#job").dataset.running = "yes";
  find("#job").textContent = "Starting";
  watchUpdate();
}
let watching = false;
// The message at the top about sources that failed, as it is after an update
async function showProblem() {
  const response = await fetch("/problem");
  if (!response.ok) return;
  find("#problem").replaceWith(document.importNode(new DOMParser().parseFromString(await response.text(), "text/html").querySelector("#problem"), true));
  if (find("#problem .warning")) find("#job").classList.add("bad");
}
async function watchUpdate() {
  const label = find("#job");
  if (watching || label.dataset.running !== "yes") return;
  watching = true;
  let ranked;
  try {
    while (true) {
      const job = await (await fetch("/status")).json();
      if (job.running && ranked !== undefined && job.ranked !== ranked && feedTabs) {      // the quick sources, while a slow one goes on
        showCounts();
        toast("The first new papers are ready", "Show", () => showFeed(feedUrl()));
      }
      ranked = job.ranked;
      label.textContent = job.message;
      label.title = job.message;
      if (!job.running) {
        label.dataset.running = "no";
        label.classList.toggle("bad", job.failed);
        await showProblem();
        if (job.failed) return;
        find("#rerank").classList.toggle("due", job.stale);
        if (find("#total")) find("#total").textContent = `${job.scanned.toLocaleString("en-US")} scanned in total`;
        if (feedTabs && !find("#view .paper")) await showFeed(feedUrl(), { push: false });
        else if (job.added === 0) { if (feedTabs) showCounts(); toast(job.message === "Up to date" ? "No new papers" : job.message); }
        else if (feedTabs) { showCounts(); toast("New papers are ready", "Show", () => showFeed(feedUrl())); }
        else toast("Update finished");
        return;
      }
      await new Promise((resolve) => setTimeout(resolve, 400));
    }
  } catch {
    label.dataset.running = "no";
    label.textContent = "The app has stopped";
  } finally { watching = false; }
}
watchUpdate();

// ---------- light and dark ----------

function switchTheme() {
  const system = matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
  const root = document.documentElement;
  const next = (root.dataset.theme || system) === "dark" ? "light" : "dark";
  if (next === system) delete root.dataset.theme; else root.dataset.theme = next;      // matching the system means following it
  try { if (next === system) localStorage.removeItem("theme"); else localStorage.setItem("theme", next); } catch {}
}

// ---------- clicks ----------

const clicks = [
  [".title", (button) => {
    const more = find(".more", button.closest(".body"));
    const row = button.closest(".paper");
    more.hidden = !more.hidden;
    button.setAttribute("aria-expanded", String(!more.hidden));
    if (row.closest("#view")) leaveOthers(more.hidden ? null : paperOf(row));
    return more.hidden ? null : fillTabs(row);
  }],
  ["#tab-menu, #zotero-menu", () => {}],
  [".to-zotero", openCollections],
  [".rating > button", rate],
  [".per-tab li:has(.pick) b", (name) => rate(find(".pick", name.closest("li")))],
  [".unrate", unrate],
  [".sides > button", (button) => {
    find("[name=side]").value = button.dataset.side;
    all("button", button.parentElement).forEach((each) => press(each, each === button));
    button.closest(".pane").scrollTo({ top: 0 });
    return catchUp();
  }],
  [".save", async (button) => {
    const saved = !pressed(button);
    await post("/save", { paper: paperOf(button), saved });
    all(`[data-paper="${paperOf(button)}"] .save`).forEach((each) => press(each, saved));
  }],
  [".show-more", (button) => { more = Number(button.dataset.more); return catchUp(); }],
  [".rerank", async (button) => {
    if (settings && !await saveSettings()) return;
    button.closest(".toast")?.remove();
    await rerank();
  }],
  [".update", async (button) => {
    if (settings && !await saveSettings()) return;
    button.closest(".toast")?.remove();
    await startUpdate();
  }],
  ["#refetch", () => startUpdate({ refetch: true })],
  ["#theme", switchTheme],
  ["#auto-cutoff", () => setCutoff("auto")],
  ["#problem .close", async (button) => {
    const box = button.closest(".warning");
    await post("/problem/close", { key: box.dataset.key });
    find("#job").classList.remove("bad");
    dismiss(box);
  }],
  [".toast .close, #report .close", (button) => dismiss(button.closest(".toast, #report"))],
  ["#open-add", () => { find("#add").showModal(); all("#add .strip").forEach((strip) => { placePill(strip, { glide: false }); markEdges(strip); }); }],
  ["#open-how", () => find("#how").showModal()],
  ["dialog .close", (button) => button.closest("dialog").close()],
  ["#load-zotero", loadZotero],
  [".chip", openMenu],
  [".clear", clearRatings],
  ["#rating-tabs > button", showRatingsIn],
  ["button.choose", (button) => { press(button, !pressed(button)); nameNext(); drawTally(); }],
  ["#next", assignNext],
  ["[data-panels] > button", (button) => {
    showPanel(button.parentElement, button.dataset.panel);
    if (settings) history.replaceState(null, "", `#${button.dataset.panel}`);
  }],
  [".find-author", searchAuthors],
  [".add-tab", (button) => {
    const kind = button.parentElement.id.replace("panel-", "");
    const card = find(`#new-${kind}`).content.cloneNode(true).firstElementChild;
    find(".tab-cards", button.parentElement).append(card);
    nameCards();
    find("[name=tab_name]", card).focus();
  }],
  [".remove-tab", (button) => {
    const card = button.closest(".tab-card");
    const next = card.nextElementSibling, cards = card.parentElement;
    card.remove();
    changed();
    toast(`Removed ${find("[name=tab_name]", card).value || "tab"}`, "Undo", () => { if (next) next.before(card); else cards.append(card); changed(); }, 30);
  }],
  [".token", (button) => {
    const box = button.closest(".tokens");
    drawTokens(box, tokenValues(box).filter((value) => value !== button.textContent));
    changed();
  }],
  ["#find-journal", searchJournals],
  ["#starter", async (button) => { showJournals(await post("/journals", { starter: true })); button.remove(); }],
  ["#journals .remove", async (button) => showJournals(await post("/journals", { remove: button.dataset.issn }))],
];
document.addEventListener("click", (event) => {
  if (event.target.matches("dialog")) { event.target.close(); return; }      // a click on the backdrop
  for (const [selector, action] of clicks) {
    const target = event.target.closest(selector);
    if (target) { attempt(() => action(target)); return; }
  }
});
