// Demo mode (VITE_DEMO=1): answers the dashboard's API calls in the browser with sample data,
// so the UI can be hosted as a static site without the backend. The disease checker runs the
// same naive Bayes as ml/disease/kb.py on the exported knowledge base (public/demo/disease_kb.json).
import type { AxiosResponse, InternalAxiosRequestConfig } from "axios";

const now = () => Date.now() / 1000;
const NAMES = ["Gauri", "Kamdhenu", "Nandini", "Lakshmi", "Shyama", "Ganga", "Radha", "Kapila", "Sundari", "Bhuri", "Dhauli", "Chandni"];
const BREEDS = ["Gir", "Sahiwal", "HF cross", "Tharparkar", "Murrah"];

function rand(seed: number) {
  const x = Math.sin(seed * 9301 + 49297) * 233280;
  return x - Math.floor(x);
}

const animals = NAMES.map((name, i) => {
  const fever = i === 2;
  const offline = i === 9;
  return {
    animal_id: `cow-${String(i + 1).padStart(2, "0")}`,
    name,
    breed: BREEDS[i % BREEDS.length],
    sex: "F" as const,
    notes: null,
    online: !offline,
    hr: Math.round(62 + rand(i) * 14 + (fever ? 18 : 0)),
    spo2: Math.round(95 + rand(i + 50) * 4),
    body_temp: +(38.4 + rand(i + 9) * 0.6 + (fever ? 1.5 : 0)).toFixed(1),
    activity: +(0.3 + rand(i + 3) * 0.6).toFixed(2),
    battery: Math.round(55 + rand(i + 7) * 45),
    status: fever ? "critical" : i === 5 ? "warning" : offline ? "info" : "ok",
    open_alerts: fever || i === 5 || offline ? 1 : 0,
  };
});

let alertSeq = 0;
const mkAlert = (ago: number, kind: string, severity: string, message: string, animal_id: string | null, value: number | null, station_id: string | null = null) => ({
  id: ++alertSeq, ts: now() - ago, kind, severity, message, animal_id, station_id, value, source: "processor", acked_at: null, acked_by: null,
});
const alerts = [
  mkAlert(240, "fever", "critical", "Nandini: body temperature 40.3 °C, 1.4 °C above the herd median", "cow-03", 40.3),
  mkAlert(1900, "estrus", "warning", "Radha: activity 2.6× her baseline for 3 h — likely in heat, plan AI in 12 h", "cow-06", 2.6),
  mkAlert(3600, "heat_stress", "warning", "Barn THI 79 — moderate heat stress, run fans and give water", null, 79, "barn1"),
  mkAlert(7200, "collar_offline", "info", "Dhauli: collar silent for 42 min", "cow-10", null),
  mkAlert(14000, "gate_open", "info", "Barn gate opened at night", null, null, "barn1"),
  mkAlert(26000, "lameness", "warning", "Kapila: steps down 45% for 2 days — check hooves", "cow-08", 0.55),
];

function envPoints(hours: number) {
  const n = 120, step = (hours * 3600) / n, t0 = now() - hours * 3600;
  return Array.from({ length: n }, (_, i) => {
    const ts = t0 + i * step, h = ((ts / 3600 + 5.5) % 24);
    const temp = +(27 + 6 * Math.sin(((h - 9) / 24) * 2 * Math.PI) + rand(i) * 0.6).toFixed(2);
    const humidity = +(62 - 12 * Math.sin(((h - 9) / 24) * 2 * Math.PI) + rand(i + 1) * 3).toFixed(1);
    const thi = +(1.8 * temp + 32 - (0.55 - 0.0055 * humidity) * (1.8 * temp - 26)).toFixed(1);
    const dew = +(temp - (100 - humidity) / 5).toFixed(1);
    return { station_id: "barn1", ts, temp, humidity, pressure: +(1008 + rand(i + 2) * 3).toFixed(1), thi, dew_point: dew, tilt: 0.4, vibration: 0.01 };
  });
}

function history(id: string, hours: number) {
  const a = animals.find((x) => x.animal_id === id) ?? animals[0];
  const n = 150, step = (hours * 3600) / n, t0 = now() - hours * 3600, k = NAMES.indexOf(a.name);
  return Array.from({ length: n }, (_, i) => {
    const ts = t0 + i * step, h = ((ts / 3600 + 5.5) % 24), day = h > 6 && h < 19 ? 1 : 0.35;
    const late = i > n * 0.85 && a.status === "critical" ? 1.4 : 0;
    return {
      ts,
      hr: +(64 + rand(i + k) * 8 + day * 6 + late * 10).toFixed(1),
      spo2: +(96 + rand(i * 3 + k) * 2.5).toFixed(1),
      body_temp: +(38.5 + rand(i * 7 + k) * 0.3 + late).toFixed(2),
      activity: +(day * (0.5 + rand(i * 5 + k) * 0.5)).toFixed(2),
      steps: Math.round(day * (30 + rand(i + 11 * k) * 60)),
    };
  });
}

type Kb = {
  likelihood: Record<string, number>;
  leak: number;
  categories: Record<string, unknown>;
  species: Record<string, { symptoms: { id: string }[]; diseases: Disease[] }>;
};
type Disease = {
  id: string; prevalence: number; symptoms: Record<string, number>; name: unknown; about: unknown; action: unknown; prevent: unknown;
  urgency: string; contagious: boolean; zoonotic: boolean;
};
type Body = { species: string; symptoms: string[]; mode?: string } & Record<string, unknown>;
let kbCache: Promise<Kb> | null = null;
const loadKb = () => (kbCache ??= fetch(`${import.meta.env.BASE_URL}demo/disease_kb.json`).then((r) => r.json()));

function predict(kb: Kb, species: string, selected: string[]) {
  const sp = kb.species[species];
  const valid = new Set(sp.symptoms.map((s) => s.id));
  const chosen = [...new Set(selected)].filter((s) => valid.has(s));
  if (!chosen.length) return { species, results: [], selected: [], unknown: selected, ask_about: [], emergency: false };
  const scored = sp.diseases.map((d) => ({
    d,
    lp: Math.log(d.prevalence) + chosen.reduce((s, c) => s + Math.log(kb.likelihood[String(d.symptoms[c] ?? 0)] ?? kb.leak), 0),
  }));
  const m = Math.max(...scored.map((s) => s.lp));
  const total = scored.reduce((s, x) => s + Math.exp(x.lp - m), 0);
  const ranked = scored.map((x) => ({ p: Math.exp(x.lp - m) / total, d: x.d })).sort((a, b) => b.p - a.p);
  const results: ({ probability: number; also_check: string[]; urgency: string } & Record<string, unknown>)[] = [];
  for (const { p, d } of ranked.slice(0, 5)) {
    if (p < 0.01 && results.length) break;
    const missing = Object.entries(d.symptoms)
      .filter(([s, w]) => !chosen.includes(s) && w >= 2 && valid.has(s))
      .sort((a, b) => b[1] - a[1])
      .map(([s]) => s);
    results.push({
      id: d.id, probability: Math.round(p * 1000) / 1000,
      match: p >= 0.5 ? "strong" : p >= 0.15 ? "possible" : "less likely",
      matched: chosen.filter((s) => s in d.symptoms), also_check: missing.slice(0, 4),
      name: d.name, about: d.about, action: d.action, prevent: d.prevent, urgency: d.urgency, contagious: d.contagious, zoonotic: d.zoonotic,
    });
  }
  const ask: Record<string, number> = {};
  for (const r of results.slice(0, 3)) for (const s of r.also_check) ask[s] = (ask[s] ?? 0) + r.probability;
  return {
    species, results, selected: chosen, unknown: selected.filter((s) => !valid.has(s)),
    ask_about: Object.entries(ask).sort((a, b) => b[1] - a[1]).slice(0, 6).map(([s]) => s),
    emergency: results.some((r) => r.urgency === "emergency" && r.probability >= 0.15),
  };
}

const roverStatus = () => ({
  rover_id: "rover1", mode: "follow", battery: 78, distance_cm: 142, blocked: false, left_dps: 120, right_dps: 104,
  camera: "picamera2", detector: "yolo11n", targets: 7, seen: { cow: 7 }, fps: 14.8, mock: false, stop_cm: 20, person_close: false, safety: null,
  source: "rover1", link: true, state: "follow: cow, approaching", ultrasonic: true, target: { kind: "auto", value: null },
  belts: { C001: -52, C014: -71 },
  last_mission: { name: "find", result: "C001: reached a cow (only one here, signal -43 dBm)", ts: Date.now() / 1000 - 900 },
});

/** A drive through a small yard: out, around two things, back. */
const roverMap = () => {
  const trail: [number, number][] = [];
  for (let i = 0; i <= 60; i++) trail.push([Math.round(150 * Math.sin(i / 20)), Math.round(70 * Math.sin(i / 9))]);
  const ring = (cx: number, cy: number, r: number): [number, number][] =>
    Array.from({ length: 14 }, (_, i) => [cx + r * Math.cos(i / 2.2), cy + r * Math.sin(i / 2.2)]);
  return {
    x: 21, y: 26, heading: -20, size_cm: 30, trail, obstacles: [...ring(70, -60, 18), ...ring(120, 120, 25)],
    path: [[60, 10], [110, 30], [170, 60]], goal: [170, 60], belt: [190, 70, 45], calibrated: true,
  };
};

const roverEvents = () => [
  { id: 2, ts: Date.now() / 1000 - 900, kind: "found", text: "C001: reached a cow (only one here, signal -43 dBm)", photo: true },
  { id: 1, ts: Date.now() / 1000 - 5400, kind: "patrol", text: "Patrol finished: 6 cow, 1 person", photo: false },
];

const droneStatus = () => ({
  source: "mjpeg:drone1", detector: "aerial.onnx@416", fps: 15, vision_fps: 8, seen: { cow: 37 }, link: true,
  flight: {
    link: true, mode: "LOITER", armed: true, alt_m: 12.4, climb_ms: 0.0, battery_v: 11.9, landing: false, zone: "idle", zone_what: [],
    held: false, alert: null, pad_seen: false, mission: { spec: "hover:alt=12,time=30", state: "flying", items: 4 }, recording: "flight_2026-11-30_1712.avi",
    landings: [
      { ts: now() - 86400, descent_ms: 0.31, peak_g: 1.3, battery_v: 11.6, verdict: "OK" },
      { ts: now() - 90000, descent_ms: 0.33, peak_g: 1.4, battery_v: 11.5, verdict: "OK" },
    ],
  },
});

async function route(method: string, url: string, params: Record<string, string | number | boolean | undefined>, body: Body): Promise<[number, unknown]> {
  const path = url.replace(/^https?:\/\/[^/]+/, "").split("?")[0];
  let m: RegExpMatchArray | null;
  if (path === "/api/auth/login") return [200, { token: "demo" }];
  if (path === "/api/summary") {
    const open: Record<string, number> = {};
    for (const a of alerts) if (!a.acked_at) open[a.severity] = (open[a.severity] ?? 0) + 1;
    return [200, { animals: animals.length, online: animals.filter((a) => a.online).length, open_alerts: open, environment: [envPoints(1).slice(-1)[0]] }];
  }
  if (path === "/api/animals") return [200, animals.map((a) => ({ ...a, last_seen: a.online ? now() - 20 : now() - 2520 }))];
  if ((m = path.match(/^\/api\/animals\/([^/]+)\/history$/))) return [200, { animal_id: m[1], bucket_seconds: 600, points: history(m[1], Number(params.hours ?? 24)) }];
  if ((m = path.match(/^\/api\/animals\/([^/]+)$/))) {
    const a = animals.find((x) => x.animal_id === m![1]);
    if (!a) return [404, { detail: "Unknown animal" }];
    if (method === "patch") Object.assign(a, body);
    const h = history(a.animal_id, 1).slice(-1)[0];
    return [200, { ...a, first_seen: now() - 86400 * 40, last_seen: a.online ? now() - 20 : now() - 2520, latest: { ...h, battery: a.battery, rssi: -61 }, open_alerts: alerts.filter((x) => x.animal_id === a.animal_id && !x.acked_at) }];
  }
  if ((m = path.match(/^\/api\/alerts\/(\d+)\/ack$/))) {
    const a = alerts.find((x) => x.id === Number(m![1]));
    if (a) Object.assign(a, { acked_at: now(), acked_by: "demo" });
    return [200, { acked: Number(m[1]) }];
  }
  if (path === "/api/alerts") {
    let list = alerts.slice();
    if (params.open === true || params.open === "true") list = list.filter((a) => !a.acked_at);
    if (params.severity) list = list.filter((a) => a.severity === params.severity);
    return [200, list.slice(0, Number(params.limit ?? 100))];
  }
  if (path === "/api/env") return [200, { bucket_seconds: 720, points: envPoints(Number(params.hours ?? 24)) }];
  if (path === "/api/stations") {
    const last = envPoints(1).slice(-1)[0];
    return [200, [{ ...last, name: "Main barn", last_seen: now() - 15, online: true, pressure_trend_3h: -0.8, open_alerts: 1, hello: "ip 10.0.0.12", gate: "gate_closed" }]];
  }
  if (path === "/api/stations/events")
    return [200, [
      { ts: now() - 14000, station_id: "barn1", kind: "gate_open", value: null, detail: "night" },
      { ts: now() - 13600, station_id: "barn1", kind: "gate_closed", value: null, detail: null },
      { ts: now() - 40000, station_id: "barn1", kind: "knock", value: 1.8, detail: null },
    ]];
  if (path === "/api/rover/status") return [200, roverStatus()];
  if (path === "/api/rover/map") return [200, roverMap()];
  if (path === "/api/rover/events") return [200, roverEvents()];
  if (path === "/api/drone/status") return [200, droneStatus()];
  if (path.startsWith("/api/rover/")) return [200, { ok: true, mode: body?.mode ?? "follow" }];
  if (path === "/api/public/disease/kb") {
    const kb = await loadKb(), sp = kb.species[String(params.species)];
    if (!sp) return [400, { detail: "unknown species" }];
    return [200, { species: params.species, categories: kb.categories, symptoms: sp.symptoms, diseases: sp.diseases.length }];
  }
  if (path === "/api/public/disease/predict") return [200, predict(await loadKb(), body.species, body.symptoms)];
  return [404, { detail: "Not available in the demo" }];
}

export async function demoAdapter(config: InternalAxiosRequestConfig): Promise<AxiosResponse> {
  const body = typeof config.data === "string" ? JSON.parse(config.data || "null") : config.data;
  const [status, data] = await route((config.method ?? "get").toLowerCase(), config.url ?? "", config.params ?? {}, body);
  await new Promise((r) => setTimeout(r, 120));
  const response = { data, status, statusText: String(status), headers: {}, config } as AxiosResponse;
  if (status >= 400) {
    const { AxiosError } = await import("axios");
    throw new AxiosError(`Request failed (${status})`, String(status), config, null, response);
  }
  return response;
}

/** Still pictures standing in for the MJPEG streams: real frames run through the aerial model. */
export function demoStream(path: string): string | null {
  if (path.includes("/api/drone/")) return `${import.meta.env.BASE_URL}demo/drone.jpg`;
  if (path.includes("/api/rover/")) return `${import.meta.env.BASE_URL}demo/rover.jpg`;
  return null;
}
