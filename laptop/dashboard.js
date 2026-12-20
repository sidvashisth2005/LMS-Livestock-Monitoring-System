// Fills the dashboard page. Plain JavaScript, nothing to build.
//
// The pattern is always the same:  ask the server  ->  get data  ->  put it on the page.
// keepRefreshing() at the bottom repeats that for the page you are looking at.

const $ = (id) => document.getElementById(id);
let page = "animals";
let chosenAnimal = null;

// ---------------------------------------------------------------- small helpers
async function ask(address, body) {
  const options = body === undefined ? {} :
    { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) };
  const answer = await fetch(address, options);
  const data = await answer.json();
  if (!answer.ok) throw new Error(typeof data.detail === "string" ? data.detail : "the server refused");
  return data;
}

// make("b", {className: "x"}, "text", otherElement) creates an element. Text is never read as HTML,
// so a strange name coming from a device can't change the page.
function make(tag, properties = {}, ...children) {
  const element = Object.assign(document.createElement(tag), properties);
  element.append(...children);
  return element;
}

const show = (value, unit, digits = 0) => value == null ? "–" : value.toFixed(digits) + unit;
const clock = (time) => new Date(time * 1000).toLocaleString([], { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });

function ago(time) {
  const seconds = Math.max(0, Date.now() / 1000 - time);
  if (seconds < 90) return `${Math.round(seconds)} s ago`;
  if (seconds < 5400) return `${Math.round(seconds / 60)} min ago`;
  return clock(time);
}

function numbers(pairs) {  // [["Heart", "72 bpm"], ...] -> a small list
  const list = make("dl");
  for (const [name, value] of pairs) list.append(make("dt", {}, name), make("dd", {}, value));
  return list;
}

// ---------------------------------------------------------------- animals
async function showAnimals() {
  const [animals, alerts] = await Promise.all([ask("/api/animals"), ask("/api/alerts")]);
  if (!animals.length) {
    $("animal-list").replaceChildren(make("p", { className: "hint" }, "No readings yet. Switch a belt on, or start laptop/simulator.py."));
    return;
  }
  const focused = document.activeElement?.dataset?.animal;  // keep the keyboard's place when the cards are redrawn
  $("animal-list").replaceChildren(...animals.map((animal) => {
    const problem = alerts.find((alert) => alert.who === animal.animal && !alert.closed_at);
    const card = make("button", { className: "card" + (animal.animal === chosenAnimal ? " chosen" : "") },
      make("b", {}, animal.animal),
      make("small", {}, ago(animal.time)),
      make("span", { className: "level " + (problem ? problem.level : "good") }, problem ? problem.message : "No alerts"),
      numbers([
        ["Heart", show(animal.heart_rate, " bpm")],
        ["Oxygen", show(animal.oxygen, " %")],
        ["Body", show(animal.body_temp, " °C", 1)],
      ]));
    card.dataset.animal = animal.animal;
    card.onclick = async () => {
      chosenAnimal = animal.animal;
      await refresh();
      $("animal-detail").scrollIntoView({ behavior: "smooth" });
    };
    return card;
  }));
  if (focused) document.querySelector(`[data-animal="${CSS.escape(focused)}"]`)?.focus({ preventScroll: true });
  if (chosenAnimal) await showAnimalCharts();
}

async function showAnimalCharts() {
  const hours = $("animal-hours").value;
  const rows = await ask(`/api/history/belt/${encodeURIComponent(chosenAnimal)}?hours=${hours}`);
  $("animal-detail").hidden = false;
  $("animal-name").textContent = chosenAnimal;
  drawCharts($("animal-charts"), chosenAnimal + hours, rows, [
    { name: "Body temperature", column: "body_temp", unit: " °C", digits: 1, limit: 39.5, limitName: "fever" },
    { name: "Heart rate", column: "heart_rate", unit: " bpm", digits: 0, limit: 92, limitName: "fast" },
    { name: "Oxygen in the blood", column: "oxygen", unit: " %", digits: 0 },
    { name: "Movement", column: "movement", unit: " g", digits: 3 },
  ]);
}

// ---------------------------------------------------------------- barn
async function showBarn() {
  const barns = await ask("/api/barns");
  if (!barns.length) {
    $("barn-list").replaceChildren(make("p", { className: "hint" }, "No barn station has sent anything yet."));
    return;
  }
  $("barn-list").replaceChildren(...barns.map((barn) => make("div", { className: "card" },
    make("b", {}, barn.station),
    make("small", {}, ago(barn.time)),
    numbers([
      ["Temperature", show(barn.temp, " °C", 1)],
      ["Humidity", show(barn.humidity, " %")],
      ["Air pressure", show(barn.pressure, " hPa")],
      ["THI", show(barn.heat_index, "", 1)],
    ]))));
  const newest = barns.reduce((a, b) => (a.time > b.time ? a : b)).station;  // charts of the station heard last
  const rows = await ask(`/api/history/barn/${encodeURIComponent(newest)}?hours=24`);
  drawCharts($("barn-charts"), newest, rows, [
    { name: `${newest}: temperature, last 24 hours`, column: "temp", unit: " °C", digits: 1 },
    { name: `${newest}: humidity, last 24 hours`, column: "humidity", unit: " %", digits: 0 },
  ]);
}

// ---------------------------------------------------------------- charts
function drawCharts(box, what, rows, charts) {
  const reading = box.querySelector("details[open], .tip:not([hidden])");
  if (reading && box.dataset.what === what) return;  // somebody is reading this chart: don't redraw it now
  box.dataset.what = what;
  box.replaceChildren(...charts.map((chart) => drawChart(rows, chart)));
}

function svg(tag, attributes, text = "") {
  const element = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const name in attributes) element.setAttribute(name, attributes[name]);
  element.textContent = text;
  return element;
}

function drawChart(rows, { name, column, unit, digits, limit, limitName }) {
  const points = rows.filter((row) => row[column] != null).map((row) => ({ time: row.time, value: row[column] }));
  const card = make("div", { className: "chart" }, make("h3", {}, name));
  if (points.length < 2) {
    card.append(make("p", { className: "hint" }, "No readings in this time"));
    return card;
  }

  // The picture is WIDTH x HEIGHT units. x() and y() turn a time and a value into a place on it.
  const WIDTH = 520, HEIGHT = 190, LEFT = 46, RIGHT = 66, TOP = 10, BOTTOM = 22;
  const values = points.map((point) => point.value);
  let low = Math.min(...values), high = Math.max(...values);
  const showLimit = limit !== undefined && high + (high - low) > limit;  // only when the data comes near it
  if (showLimit) high = Math.max(high, limit);
  const room = (high - low) * 0.1 || 1;
  low = Math.max(0, low - room);
  high = high + room;
  const first = points[0], last = points[points.length - 1];
  const x = (time) => LEFT + (time - first.time) / (last.time - first.time) * (WIDTH - LEFT - RIGHT);
  const y = (value) => HEIGHT - BOTTOM - (value - low) / (high - low) * (HEIGHT - TOP - BOTTOM);

  const picture = svg("svg", { viewBox: `0 0 ${WIDTH} ${HEIGHT}`, role: "img", "aria-label": name });
  for (const value of [low, (low + high) / 2, high]) {
    picture.append(svg("line", { class: "grid", x1: LEFT, x2: WIDTH - RIGHT, y1: y(value), y2: y(value) }));
    picture.append(svg("text", { x: LEFT - 6, y: y(value) + 4, "text-anchor": "end" }, value.toFixed(digits)));
  }
  picture.append(svg("text", { x: LEFT, y: HEIGHT - 4 }, clock(first.time)));
  picture.append(svg("text", { x: WIDTH - RIGHT, y: HEIGHT - 4, "text-anchor": "end" }, clock(last.time)));
  if (showLimit) {
    picture.append(svg("line", { class: "limit", x1: LEFT, x2: WIDTH - RIGHT, y1: y(limit), y2: y(limit) }));
    picture.append(svg("text", { x: LEFT + 4, y: y(limit) - 5 }, `${limitName} ${limit}`));
  }

  // "M" lifts the pen, "L" draws a line. Lift it where readings are missing for a long time.
  const longGap = 12 * (last.time - first.time) / points.length;
  const path = points.map((point, i) => {
    const lift = i === 0 || point.time - points[i - 1].time > longGap;
    return `${lift ? "M" : "L"}${x(point.time).toFixed(1)} ${y(point.value).toFixed(1)}`;
  });
  picture.append(svg("path", { class: "data", d: path.join(" ") }));
  picture.append(svg("circle", { class: "dot", cx: x(last.time), cy: y(last.value), r: 4.5 }));
  picture.append(svg("text", { x: x(last.time) + 8, y: y(last.value) + 4 }, last.value.toFixed(digits) + unit));

  // Moving over the picture shows the reading nearest to the pointer.
  const tip = make("div", { className: "tip", hidden: true });
  const cross = svg("line", { class: "cross", y1: TOP, y2: HEIGHT - BOTTOM, visibility: "hidden" });
  picture.append(cross);
  picture.onpointermove = (event) => {
    const box = picture.getBoundingClientRect();
    const at = (event.clientX - box.left) / box.width * WIDTH;
    const near = points.reduce((a, b) => (Math.abs(x(a.time) - at) < Math.abs(x(b.time) - at) ? a : b));
    cross.setAttribute("x1", x(near.time));
    cross.setAttribute("x2", x(near.time));
    cross.setAttribute("visibility", "visible");
    tip.replaceChildren(make("b", {}, near.value.toFixed(digits) + unit), clock(near.time));
    tip.hidden = false;
    const place = 14 + x(near.time) / WIDTH * box.width;
    tip.style.left = (at > WIDTH / 2 ? place - tip.offsetWidth - 12 : place + 12) + "px";
  };
  picture.onpointerleave = () => {
    tip.hidden = true;
    cross.setAttribute("visibility", "hidden");
  };

  const table = make("table");
  for (const point of points.slice().reverse())
    table.append(make("tr", {}, make("td", {}, clock(point.time)), make("td", {}, point.value.toFixed(digits) + unit)));
  card.append(picture, tip, make("details", {}, make("summary", {}, "Show the numbers"), make("div", { className: "table" }, table)));
  return card;
}

// ---------------------------------------------------------------- alerts
const isNew = (alert) => !alert.closed_at && !alert.seen;

async function countAlerts() {
  const count = (await ask("/api/alerts")).filter(isNew).length;
  $("alert-count").textContent = count ? `(${count})` : "";
}

async function showAlerts() {
  const alerts = await ask("/api/alerts");
  $("alert-list").replaceChildren(...alerts.map((alert) => {
    const until = alert.closed_at ? `, over since ${clock(alert.closed_at)}` : ", still going on";
    const row = make("div", { className: "alert" + (alert.closed_at ? " closed" : "") },
      make("span", { className: "level " + alert.level }, alert.level),
      make("div", {}, make("b", {}, alert.who), " " + alert.message, make("br"), make("small", {}, clock(alert.time) + until)));
    if (isNew(alert)) {
      const button = make("button", {}, "Seen it");
      button.onclick = async () => { await ask(`/api/alerts/${alert.id}/seen`, {}); refresh(); };
      row.append(button);
    }
    return row;
  }));
  if (!alerts.length) $("alert-list").append(make("p", { className: "hint" }, "No alerts. All is well."));
}

// ---------------------------------------------------------------- rover
let videoOn = false;

async function showRover() {
  let rover;
  try {
    rover = await ask("/api/rover/status");
  } catch (error) {
    $("rover-state").textContent = error.message;
    $("rover-numbers").replaceChildren();
    $("video-off").hidden = false;
    videoOn = false;
    return;
  }
  $("rover-state").textContent = rover.stopped_by ? `Stopped: ${rover.stopped_by}` : rover.doing;
  const sees = Object.entries(rover.sees).map(([what, count]) => `${count} ${what}`).join(", ");
  $("rover-numbers").replaceChildren(...numbers([
    ["Camera sees", sees || "nothing it knows"],
    ["Free space ahead", rover.distance_cm == null ? "nothing near" : show(rover.distance_cm, " cm")],
    ["Battery", show(rover.battery_v, " V", 1)],
  ]).childNodes);
  $("video-off").hidden = true;
  if (!videoOn && page === "rover") {
    videoOn = true;
    $("video").src = "/api/rover/video?" + Date.now();  // a new address, so the browser really asks again
  }
}

$("video").onerror = () => { videoOn = false; };

async function roverDo(command, body) {
  try {
    await ask(`/api/rover/${command}`, body);
  } catch (error) {
    $("rover-state").textContent = error.message;
  }
}

for (const button of document.querySelectorAll("[data-mode]"))
  button.onclick = () => roverDo("mode", { mode: button.dataset.mode, who: button.dataset.who || "animal" });

// Driving: repeat the command 5 times a second while the button is held. If the Wi-Fi breaks, the
// commands stop coming and the rover stops by itself after half a second.
let driveTimer = null;

function startDriving(direction) {
  clearInterval(driveTimer);
  const command = () => roverDo("drive", { direction, speed: Number($("speed").value) });
  command();
  driveTimer = setInterval(command, 200);
  for (const button of document.querySelectorAll("[data-drive]"))
    button.classList.toggle("down", button.dataset.drive === direction);
}

function stopDriving() {
  if (driveTimer === null) return;
  clearInterval(driveTimer);
  driveTimer = null;
  for (const button of document.querySelectorAll("[data-drive]")) button.classList.remove("down");
  roverDo("drive", { direction: "stop", speed: 0 });
}

for (const button of document.querySelectorAll("[data-drive]")) {
  button.onpointerdown = () => startDriving(button.dataset.drive);
  button.oncontextmenu = (event) => event.preventDefault();  // a long touch must not open a menu
}
for (const letGo of ["pointerup", "pointercancel", "blur"]) window.addEventListener(letGo, stopDriving);

const ARROWS = { ArrowUp: "forward", ArrowDown: "backward", ArrowLeft: "left", ArrowRight: "right" };
window.addEventListener("keydown", (event) => {
  if (page !== "rover" || !ARROWS[event.key] || event.target.id === "speed") return;
  event.preventDefault();
  if (!event.repeat) startDriving(ARROWS[event.key]);
});
window.addEventListener("keyup", (event) => { if (ARROWS[event.key]) stopDriving(); });

$("power-off").onclick = () => {
  if (confirm("Switch the rover's computer off? You must unplug and plug its power to start it again."))
    roverDo("power-off", {});
};

// ---------------------------------------------------------------- disease checker
const WORDS = {
  en: { emergency: "Emergency: call a vet now", soon: "See a vet soon", manage: "Can be managed, watch closely",
        spreads: "Spreads to other animals.", people: "Can spread to people.", prevent: "Prevent it: ",
        check: "Also look for: ", none: "Tick a sign to see possible diseases." },
  hi: { emergency: "आपातकाल: अभी डॉक्टर बुलाएं", soon: "जल्दी डॉक्टर को दिखाएं", manage: "संभाला जा सकता है, ध्यान रखें",
        spreads: "दूसरे पशुओं में फैलता है।", people: "इंसानों में फैल सकता है।", prevent: "बचाव: ",
        check: "यह भी देखें: ", none: "संभावित रोग देखने के लिए कोई लक्षण चुनें।" },
  hl: { emergency: "Emergency: abhi doctor bulayein", soon: "Jaldi doctor ko dikhayein", manage: "Sambhala ja sakta hai, dhyan rakhein",
        spreads: "Dusre pashuon me failta hai.", people: "Insaanon me fail sakta hai.", prevent: "Bachav: ",
        check: "Yeh bhi dekhein: ", none: "Sambhavit rog dekhne ke liye koi lakshan chunein." },
};
const URGENCY = { emergency: "critical", soon: "warning", manage: "info" };
const ticked = new Set();
let signs = { groups: {}, signs: [] };

async function loadSigns() {
  signs = await ask(`/api/disease/${$("species").value}`);
  ticked.clear();
  showSigns();
}

function showSigns() {
  const language = $("language").value;
  $("signs").replaceChildren();
  for (const [group, title] of Object.entries(signs.groups)) {
    const inGroup = signs.signs.filter((sign) => sign.cat === group);
    if (!inGroup.length) continue;
    $("signs").append(make("h2", {}, title[language]));
    for (const sign of inGroup) {
      const box = make("input", { type: "checkbox", checked: ticked.has(sign.id) });
      box.onchange = () => {
        if (box.checked) ticked.add(sign.id);
        else ticked.delete(sign.id);
        showResults();
      };
      $("signs").append(make("label", {}, box, sign.name[language], make("small", {}, sign.short[language])));
    }
  }
  showResults();
}

async function showResults() {
  const language = $("language").value, words = WORDS[language];
  const results = await ask("/api/disease", { species: $("species").value, signs: [...ticked] });
  const signName = (id) => signs.signs.find((sign) => sign.id === id).name[language];
  $("results").replaceChildren(...results.map((disease) => {
    const card = make("div", { className: "result" },
      make("h3", {}, make("span", {}, disease.name[language]), make("span", {}, `${disease.percent} %`)),
      make("span", { className: "level " + URGENCY[disease.urgency] }, words[disease.urgency]),
      make("p", {}, disease.about[language]),
      make("p", {}, disease.action[language]),
      make("p", {}, make("b", {}, words.prevent), disease.prevent[language]));
    if (disease.contagious) card.append(make("p", {}, words.spreads));
    if (disease.zoonotic) card.append(make("p", {}, words.people));
    if (disease.also_check.length)
      card.append(make("p", { className: "hint" }, words.check + disease.also_check.map(signName).join(", ")));
    return card;
  }));
  if (!results.length) $("results").append(make("p", { className: "hint" }, words.none));
}

$("species").onchange = loadSigns;
$("language").onchange = showSigns;
$("clear-signs").onclick = () => { ticked.clear(); showSigns(); };

// ---------------------------------------------------------------- changing pages and refreshing
const PAGES = { animals: showAnimals, barn: showBarn, alerts: showAlerts, rover: showRover, disease: async () => {} };

async function refresh() {
  try {
    await Promise.all([PAGES[page](), countAlerts()]);
    $("problem").hidden = true;
  } catch (error) {
    $("problem").textContent = "Can't show the newest data: " + error.message;
    $("problem").hidden = false;
  }
}

function openPage(name) {
  stopDriving();
  page = name;
  for (const section of document.querySelectorAll("main > section")) section.hidden = section.id !== name;
  for (const button of document.querySelectorAll("[data-page]")) button.classList.toggle("now", button.dataset.page === name);
  if (name !== "rover") {  // stop the video when nobody watches
    $("video").removeAttribute("src");
    videoOn = false;
  }
  if (name === "disease" && !signs.signs.length) loadSigns();
  history.replaceState(null, "", "#" + name);  // so reloading the page opens the same tab
}

for (const button of document.querySelectorAll("[data-page]"))
  button.onclick = () => { openPage(button.dataset.page); refresh(); };
$("animal-hours").onchange = refresh;

async function keepRefreshing() {  // the rover page every second, the others every 5
  await refresh();
  setTimeout(keepRefreshing, page === "rover" ? 1000 : 5000);
}

const asked = location.hash.slice(1);
openPage(PAGES[asked] ? asked : "animals");
keepRefreshing();
