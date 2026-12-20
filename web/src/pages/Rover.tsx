import { useCallback, useEffect, useRef, useState } from "react";
import { ArrowDown, ArrowLeft, ArrowRight, ArrowUp, Bot, Hand, OctagonX, Pause, Power } from "lucide-react";
import { api, authedUrl, errorText } from "../api";
import { Card, ErrorNote, Page } from "../components/ui";
import Events from "../components/rover/Events";
import MapView from "../components/rover/MapView";
import Missions, { type LastMission } from "../components/rover/Missions";
import { fmt } from "../format";
import { busy } from "../update";

type Mode = "idle" | "manual" | "follow";
type Doing = Mode | "patrol" | "find" | "home" | "guard" | "scan" | "calibrate";
type Basic = "forward" | "backward" | "left" | "right";
type Direction = Basic | `${"forward" | "backward"}-${"left" | "right"}` | "stop";

/** Somebody the camera sees, with a number that stays the same while they are around. */
export interface Seen {
  id: number;
  name: string;
  in_view: boolean;
  followed: boolean;
  cm: number | null;
  by_sonar?: boolean; // too near for the camera: followed by the ultrasonic alone
}

interface RoverStatus {
  rover_id: string;
  mode: Doing;
  state?: string;
  battery: number | null;
  distance_cm: number | null;
  blocked: boolean;
  left_dps: number;
  right_dps: number;
  camera: string;
  detector: string;
  targets: number;
  seen?: Record<string, number>;
  fps: number | null;
  mock: boolean;
  stop_cm?: number;
  person_close?: boolean;
  safety?: string | null;
  ultrasonic?: boolean;
  target?: { kind: "auto" | "label" | "track"; value: string | number | null };
  belts?: Record<string, number>;
  last_mission?: LastMission | null;
  who?: Seen[];
  in_front?: { label: string; cm: number; coming: boolean } | null;
  calibrated?: boolean;
}

const TARGETS = [
  ["", "Nearest farm animal"],
  ["person", "Nearest person"],
  ["animal", "Any animal"],
  ["cow", "Cow"],
  ["dog", "Dog"],
  ["cat", "Cat"],
  ["sheep", "Sheep"],
  ["horse", "Horse"],
  ["bird", "Bird"],
];

/** Why forward motion is blocked, in words: the rover's own reason, else person, else obstacle. */
function blockedText(s: RoverStatus): string {
  if (s.safety) return `${s.safety[0].toUpperCase()}${s.safety.slice(1)} — stopped`;
  if (s.person_close) return "Person close — forward blocked";
  if (s.distance_cm != null) return `Obstacle ${s.distance_cm.toFixed(0)} cm — forward blocked`;
  return "Obstacle very close — forward blocked";
}

const capital = (s: string) => s[0].toUpperCase() + s.slice(1);

/** "person 2, 140 cm" for the one it follows now. */
function followedText(who: Seen[]): string | null {
  const one = who.find((p) => p.followed);
  if (!one) return null;
  if (one.by_sonar) return `${capital(one.name)}, very near (by the ultrasonic)`;
  return `${capital(one.name)}${one.in_view ? (one.cm == null ? "" : `, ${one.cm} cm away`) : ", out of view"}`;
}

const KEYS: Record<string, Basic | "stop"> = {
  w: "forward", arrowup: "forward",
  s: "backward", arrowdown: "backward",
  a: "left", arrowleft: "left",
  d: "right", arrowright: "right",
  " ": "stop", x: "stop",
};

/** What is held now, oldest first, as one direction: up + left = forward-left; of opposites the newest counts. */
function combined(held: Basic[]): Direction | null {
  const newest = (a: Basic, b: Basic) => held.filter((d) => d === a || d === b).pop();
  const along = newest("forward", "backward") as "forward" | "backward" | undefined;
  const side = newest("left", "right") as "left" | "right" | undefined;
  return along && side ? `${along}-${side}` : (along ?? side ?? null);
}

const POLL_MS = 500; // the list of who is in view has to be live
const REPEAT_MS = 200; // the rover stops by itself if commands stop arriving (watchdog)

export default function Rover() {
  const [status, setStatus] = useState<RoverStatus | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [speed, setSpeed] = useState(40);
  const [held, setHeld] = useState<Direction | null>(null);
  const [streamKey, setStreamKey] = useState(0);
  const repeat = useRef<number | undefined>(undefined);
  const pressed = useRef(new Map<string, Basic>()); // keys and buttons held now, the newest last
  const speedNow = useRef(speed); // moving the slider must not interrupt driving

  const poll = useCallback(async () => {
    try {
      const { data } = await api.get<RoverStatus>("/api/rover/status");
      setStatus(data);
      setError(null);
    } catch (e) {
      setStatus(null);
      setError(errorText(e));
    }
  }, []);

  useEffect(() => {
    poll();
    const t = window.setInterval(poll, POLL_MS);
    return () => window.clearInterval(t);
  }, [poll]);

  useEffect(() => {
    speedNow.current = speed;
  }, [speed]);

  const send = useCallback(async (direction: Direction) => {
    try {
      await api.post("/api/rover/control", { direction, speed: speedNow.current });
    } catch (e) {
      setError(errorText(e));
    }
  }, []);

  const drive = useCallback(() => {
    window.clearInterval(repeat.current);
    repeat.current = undefined;
    const d = combined([...pressed.current.values()]);
    setHeld(d);
    busy.driving = d !== null;
    send(d ?? "stop");
    if (d) repeat.current = window.setInterval(() => send(d), REPEAT_MS);
  }, [send]);

  const press = useCallback(
    (id: string, d: Basic) => {
      pressed.current.delete(id); // so that it becomes the newest
      pressed.current.set(id, d);
      drive();
    },
    [drive],
  );

  const lift = useCallback(
    (id: string) => {
      if (pressed.current.delete(id)) drive();
    },
    [drive],
  );

  /** Stop at once; what is still held has to be pressed again. */
  const stop = useCallback(() => {
    pressed.current.clear();
    drive();
  }, [drive]);

  useEffect(() => {
    const down = (e: KeyboardEvent) => {
      const key = e.key.toLowerCase();
      const d = KEYS[key];
      if (!d || e.ctrlKey || e.metaKey || e.altKey) return; // Ctrl+S, Ctrl+A ... are not driving
      // typing in a text box is not driving; sliders and tick boxes are fine (they keep the focus after a click)
      const el = e.target as HTMLElement | null;
      if (el?.tagName === "TEXTAREA" || (el?.tagName === "INPUT" && !["range", "checkbox"].includes((el as HTMLInputElement).type))) return;
      e.preventDefault(); // no scrolling with the arrows
      if (e.repeat) return;
      if (d === "stop") stop();
      else press(key, d);
    };
    const up = (e: KeyboardEvent) => lift(e.key.toLowerCase());
    const blur = () => {
      if (pressed.current.size) stop(); // not driving: leave a mission alone
    };
    window.addEventListener("keydown", down);
    window.addEventListener("keyup", up);
    window.addEventListener("blur", blur);
    return () => {
      window.removeEventListener("keydown", down);
      window.removeEventListener("keyup", up);
      window.removeEventListener("blur", blur);
      window.clearInterval(repeat.current);
      busy.driving = false;
    };
  }, [press, lift, stop]);

  const setMode = async (mode: Mode) => {
    try {
      await api.post("/api/rover/mode", { mode });
      poll();
    } catch (e) {
      setError(errorText(e));
    }
  };

  const setTarget = async (body: { label?: string; track?: number; x?: number; y?: number }) => {
    try {
      await api.post("/api/rover/target", body);
      setError(null);
      poll();
      return true;
    } catch (e) {
      setError(errorText(e));
      return false;
    }
  };

  /** Tap somebody in the video to follow them (during "find" the mission waits for this choice). */
  const tap = async (e: React.MouseEvent<HTMLImageElement>) => {
    const r = e.currentTarget.getBoundingClientRect();
    const ok = await setTarget({ x: (e.clientX - r.left) / r.width, y: (e.clientY - r.top) / r.height });
    if (ok && status?.mode !== "find") setMode("follow");
  };

  const [stopped, setStopped] = useState<string | null>(null);

  const shutdown = async () => {
    const sure = window.confirm(
      "Stop the rover and the dashboard?\n\nThe rover's Pi shuts down cleanly and this dashboard goes offline. " +
        "Switch the rover on again to bring both back (the link comes on Telegram).",
    );
    if (!sure) return;
    try {
      const { data } = await api.post("/api/rover/shutdown");
      setStopped(`Rover: ${data.rover}. Dashboard: ${data.dashboard}.`);
    } catch (e) {
      setError(errorText(e));
    }
  };

  const online = status !== null;
  const who = status?.who ?? [];
  const target = status?.target;
  const chosen = target?.kind === "track" ? `#${target.value}` : target?.kind === "label" ? String(target.value) : "";
  const ahead = status?.in_front;
  const dist = status?.distance_cm;

  if (stopped) {
    return (
      <Page title="Rover and dashboard stopped" subtitle={stopped}>
        <Card>
          <div className="flex items-start gap-3">
            <Power className="mt-1 h-6 w-6 shrink-0 text-red-600" />
            <div className="space-y-2 text-forest-800">
              <p>The rover's Pi is shutting down. Wait until its green light stops blinking before switching the power off.</p>
              <p>This dashboard goes offline in a few seconds.</p>
              <p className="font-semibold">To start again: switch the rover on. About a minute later the dashboard is back and its link arrives on Telegram.</p>
            </div>
          </div>
        </Card>
      </Page>
    );
  }

  return (
    <Page
      wide
      title="Rover"
      subtitle={online ? `${status.rover_id} · camera ${status.camera} · detector ${status.detector}${status.mock ? " · simulated hardware" : ""}` : "Not connected"}
      actions={
        <button
          onClick={shutdown}
          className="inline-flex items-center gap-2 rounded-lg bg-red-600 px-3 py-1 text-xs font-semibold text-white shadow-sm hover:bg-red-700"
        >
          <Power className="h-4 w-4" /> Stop rover &amp; dashboard
        </button>
      }
    >
      <ErrorNote text={error} />
      {status?.ultrasonic === false && (
        <p className="mb-4 rounded-xl bg-amber-100 px-4 py-2 text-sm text-amber-900">
          The ultrasonic gives no reading: the rover does not stop for obstacles, and missions that drive are off.
        </p>
      )}
      {/* wide: controls and missions, camera, map and driving side by side. On a phone one below the other, as numbered */}
      <div className="grid items-start gap-3 lg:grid-cols-[minmax(250px,1fr)_minmax(0,2.4fr)_minmax(250px,1fr)]">
        <div className="contents lg:flex lg:flex-col lg:gap-3">
          <Card className="order-2 !p-4">
            <div className="grid grid-cols-3 gap-2">
              {([
                ["idle", Pause, "Idle"],
                ["manual", Hand, "Manual"],
                ["follow", Bot, "Follow"],
              ] as const).map(([m, Icon, label]) => (
                <button
                  key={m}
                  disabled={!online}
                  onClick={() => setMode(m)}
                  className={`flex items-center justify-center gap-1 rounded-xl border px-1 py-2 text-[13px] transition disabled:opacity-50 ${
                    status?.mode === m ? "bg-forest-600 border-transparent" : "bg-white/80 text-forest-800 hover:bg-forest-100"
                  }`}
                >
                  <Icon className="h-4 w-4 shrink-0" />
                  {label}
                </button>
              ))}
            </div>
            <label className="mt-2 flex items-center gap-2 text-sm text-forest-800">
              Follow
              <select
                value={chosen}
                disabled={!online}
                onChange={(e) => {
                  const v = e.target.value;
                  setTarget(v.startsWith("#") ? { track: Number(v.slice(1)) } : v ? { label: v } : {});
                }}
                className="min-w-0 flex-1 rounded-lg border bg-white px-2 py-1"
              >
                <optgroup label={who.length ? `In view now (${who.length})` : "Nobody in view now"}>
                  {who.map((p) => (
                    <option key={p.id} value={`#${p.id}`}>{capital(p.name)}</option>
                  ))}
                  {chosen.startsWith("#") && !who.some((p) => `#${p.id}` === chosen) && <option value={chosen}>The one you chose (gone)</option>}
                </optgroup>
                <optgroup label="Whoever is nearest">
                  {TARGETS.map(([v, text]) => (
                    <option key={v} value={v}>{text}</option>
                  ))}
                </optgroup>
              </select>
            </label>
            {followedText(who) && <p className="mt-2 text-sm text-forest-800">Following: {followedText(who)}</p>}
            {status?.state && ["manual", "follow"].includes(status.mode) && <p className="mt-1 text-sm font-medium text-forest-800">{status.state}</p>}
            <p className="mt-2 text-xs text-gray-500">Or tap somebody in the video.</p>
          </Card>

          <div className="order-5">
            <Missions
              online={online}
              mode={status?.mode}
              belts={status?.belts ?? {}}
              last={status?.last_mission}
              state={status?.state}
              calibrated={status?.calibrated !== false}
              onChange={poll}
            />
          </div>
        </div>

        <div className="contents lg:flex lg:flex-col lg:gap-3">
          <Card className="order-1 !p-3">
          {/* never taller than the window, so that everything around it stays in sight */}
          <div className="relative mx-auto aspect-[4/3] w-full max-w-[calc((100vh-12.5rem)*4/3)] overflow-hidden rounded-xl bg-black">
            {online ? (
              <img
                key={streamKey}
                src={authedUrl("/api/rover/stream.mjpg")}
                onError={() => window.setTimeout(() => setStreamKey((k) => k + 1), 2000)}
                alt="Rover camera. Tap a person or animal to follow it."
                onClick={tap}
                className="h-full w-full cursor-crosshair object-contain"
              />
            ) : (
              <div className="flex h-full items-center justify-center text-gray-400">Rover offline</div>
            )}
            <div className="pointer-events-none absolute bottom-3 left-3 flex flex-col items-start gap-1 text-sm font-semibold">
              {ahead && (
                <div className={`rounded-lg px-3 py-1 ${ahead.coming ? "bg-amber-400 text-black" : "bg-black/60 text-white"}`}>
                  {capital(ahead.label)} ahead, {ahead.cm} cm{ahead.coming ? ", coming closer" : ""}
                </div>
              )}
              {status?.blocked && <div className="rounded-lg bg-red-600 px-3 py-1 text-white">{blockedText(status)}</div>}
            </div>
            {status?.fps != null && (
              <div className="absolute bottom-3 right-3 rounded bg-black/60 px-2 py-0.5 text-xs text-white">
                {status.fps.toFixed(0)} fps
              </div>
            )}
          </div>
        </Card>
          <Card className="order-6 !p-3">
            <dl className="grid grid-cols-2 gap-x-4 text-sm sm:grid-cols-4 [&>div]:min-w-0">
              <div>
              <dt className="text-gray-500">Obstacle</dt>
              <dd className={`tabular-nums ${dist != null && dist < (status?.stop_cm ?? 20) ? "font-semibold text-red-700" : ""}`}>
                {status?.ultrasonic === false ? "no sensor" : dist == null ? "no echo" : `${dist.toFixed(0)} cm`}
              </dd>
              </div>
              <div>
              <dt className="text-gray-500">Battery</dt>
              <dd className={`tabular-nums ${status?.battery != null && status.battery < 9.5 ? "text-red-700" : ""}`}>
                {fmt(status?.battery, 2, " V")}
              </dd>
              </div>
              <div>
              <dt className="text-gray-500">Motors L / R</dt>
              <dd className="tabular-nums">{status ? `${status.left_dps.toFixed(0)} / ${status.right_dps.toFixed(0)} °/s` : "—"}</dd>
              </div>
              <div>
              <dt className="text-gray-500">In view</dt>
              <dd className="tabular-nums">
                {status?.seen && Object.keys(status.seen).length
                  ? Object.entries(status.seen)
                      .map(([label, n]) => `${n} ${label}`)
                      .join(", ")
                  : status
                    ? "nothing"
                    : "—"}
              </dd>
              </div>
            </dl>
          </Card>
          <div className="order-8">
            <Events online={online} />
          </div>
        </div>

        <div className="contents lg:flex lg:flex-col lg:gap-3">
          <div className="order-4 lg:order-none">
            <MapView online={online} who={who} />
          </div>
          <Card className="order-3 !p-4">
            <div className="mx-auto grid max-w-[170px] grid-cols-3 gap-1.5">
              <span />
              <PadButton dir="forward" held={held} press={press} lift={lift} disabled={!online}>
                <ArrowUp className="mx-auto h-6 w-6" />
              </PadButton>
              <span />
              <PadButton dir="left" held={held} press={press} lift={lift} disabled={!online}>
                <ArrowLeft className="mx-auto h-6 w-6" />
              </PadButton>
              <button
                onClick={stop}
                disabled={!online}
                className="rounded-xl bg-red-600 p-2 text-white shadow hover:bg-red-700 disabled:opacity-50"
                aria-label="Stop"
              >
                <OctagonX className="mx-auto h-6 w-6" />
              </button>
              <PadButton dir="right" held={held} press={press} lift={lift} disabled={!online}>
                <ArrowRight className="mx-auto h-6 w-6" />
              </PadButton>
              <span />
              <PadButton dir="backward" held={held} press={press} lift={lift} disabled={!online}>
                <ArrowDown className="mx-auto h-6 w-6" />
              </PadButton>
              <span />
            </div>
            <label className="mt-2 block text-sm text-forest-800">
              Speed {speed}%
              <input type="range" min={10} max={100} step={5} value={speed} onChange={(e) => setSpeed(Number(e.target.value))} className="w-full" />
            </label>
            <p className="mt-1 text-xs text-gray-500">Hold W/A/S/D or the arrows; two together for a curve. Space stops.</p>
          </Card>

        </div>
      </div>
    </Page>
  );
}

function PadButton({ dir, held, press, lift, disabled, children }: {
  dir: Basic;
  held: Direction | null;
  press: (id: string, d: Basic) => void;
  lift: (id: string) => void;
  disabled: boolean;
  children: React.ReactNode;
}) {
  return (
    <button
      disabled={disabled}
      onPointerDown={(e) => {
        e.currentTarget.setPointerCapture(e.pointerId);
        press(`button ${dir}`, dir);
      }}
      onPointerUp={() => lift(`button ${dir}`)}
      onPointerCancel={() => lift(`button ${dir}`)}
      aria-label={dir}
      className={`select-none touch-none rounded-xl border p-2 shadow-sm transition disabled:opacity-50 ${
        held?.split("-").includes(dir) ? "bg-forest-600 border-transparent" : "bg-white/80 text-forest-800 hover:bg-forest-100"
      }`}
    >
      {children}
    </button>
  );
}
