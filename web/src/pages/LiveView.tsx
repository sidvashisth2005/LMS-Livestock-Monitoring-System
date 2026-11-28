import { useCallback, useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { api, authedUrl, errorText } from "../api";
import { Card, Page } from "../components/ui";

interface FeedStatus {
  camera?: string;
  source?: string;
  detector: string;
  fps: number | null;
  vision_fps?: number;
  seen?: Record<string, number>;
  link?: boolean;
  mode?: string;
  flight?: Flight | null;
}

interface Landing {
  ts: number;
  descent_ms: number | null;
  peak_g: number | null;
  battery_v: number | null;
  verdict: "OK" | "HARD" | "BAD" | "UNKNOWN";
}

/** Pixhawk data + landing guard, from the drone Pi (null when it has no flight-controller link). */
interface Flight {
  link: boolean;
  mode: string | null;
  armed: boolean;
  alt_m: number | null;
  climb_ms: number | null;
  battery_v: number | null;
  landing: boolean;
  zone: "off" | "idle" | "clear" | "blocked";
  zone_what: string[];
  held: boolean;
  alert: string | null;
  pad_seen: boolean;
  mission: { spec: string; state: string; items: number } | null;
  recording?: string | null;
  landings: Landing[];
}

const VERDICT_STYLE: Record<Landing["verdict"], string> = {
  OK: "bg-green-100 text-green-800",
  HARD: "bg-amber-100 text-amber-800",
  BAD: "bg-red-100 text-red-800",
  UNKNOWN: "bg-gray-100 text-gray-700",
};

const num = (v: number | null | undefined, digits: number, unit: string) => (v == null ? "—" : `${v.toFixed(digits)}${unit}`);

function landingText(l: Landing) {
  return `${num(l.descent_ms, 2, " m/s")} · ${num(l.peak_g, 1, " g")} · ${num(l.battery_v, 1, " V")}`;
}

function FlightRows({ f }: { f: Flight | null | undefined }) {
  if (!f) {
    return (
      <>
        <dt className="text-gray-500">Flight</dt>
        <dd className="text-gray-500">no Pixhawk link</dd>
      </>
    );
  }
  const last = f.landings[0];
  return (
    <>
      <dt className="text-gray-500">Flight</dt>
      <dd className="tabular-nums">
        {f.link
          ? `${f.mode ?? "?"}${f.armed ? " · armed" : ""} · ${num(f.alt_m, 1, " m")} · ${num(f.climb_ms, 1, " m/s")} · ${num(f.battery_v, 1, " V")}`
          : "Pixhawk not answering"}
      </dd>
      {f.mission && (
        <>
          <dt className="text-gray-500">Mission</dt>
          <dd>
            <span className="font-medium">{f.mission.spec}</span>
            <span className="ml-2 text-gray-600">{f.mission.state}</span>
          </dd>
        </>
      )}
      {f.recording && (
        <>
          <dt className="text-gray-500">Recording</dt>
          <dd className="truncate text-red-700">● {f.recording.split("/").pop()}</dd>
        </>
      )}
      {f.alert && (
        <>
          <dt className="text-gray-500">Alert</dt>
          <dd className="font-semibold text-red-700">{f.alert}</dd>
        </>
      )}
      {(f.landing || f.held) && (
        <>
          <dt className="text-gray-500">Landing spot</dt>
          <dd>
            {f.zone === "blocked" ? (
              <span className="rounded bg-red-600 px-2 py-0.5 text-xs font-semibold text-white">
                BLOCKED: {f.zone_what.join(", ")}
                {f.held ? " · holding, lands when clear" : ""}
              </span>
            ) : f.zone === "clear" ? (
              <span className="rounded bg-green-600 px-2 py-0.5 text-xs font-semibold text-white">clear</span>
            ) : (
              <span className="text-gray-500">{f.zone === "off" ? "check off" : "checks below 5 m"}</span>
            )}
            {f.pad_seen && <span className="ml-2 text-xs text-forest-700">pad in view</span>}
          </dd>
        </>
      )}
      <dt className="text-gray-500">Last landing</dt>
      <dd>
        {last ? (
          <span className="tabular-nums">
            <span className={`mr-2 rounded px-1.5 py-0.5 text-xs font-semibold ${VERDICT_STYLE[last.verdict]}`}>{last.verdict}</span>
            {landingText(last)}
          </span>
        ) : (
          "—"
        )}
      </dd>
      {f.landings.length > 1 && (
        <>
          <dt className="text-gray-500">Earlier</dt>
          <dd className="flex flex-wrap gap-1">
            {f.landings.slice(1, 8).map((l) => (
              <span key={l.ts} title={landingText(l)} className={`rounded px-1.5 py-0.5 text-xs ${VERDICT_STYLE[l.verdict]}`}>
                {l.verdict}
              </span>
            ))}
          </dd>
        </>
      )}
    </>
  );
}

/** Polls a device's /status once a second; null while it can't be reached. */
function useStatus(path: string) {
  const [status, setStatus] = useState<FeedStatus | null>(null);
  const [error, setError] = useState<string | null>(null);
  const poll = useCallback(async () => {
    try {
      const { data } = await api.get<FeedStatus>(path);
      setStatus(data);
      setError(null);
    } catch (e) {
      setStatus(null);
      setError(errorText(e));
    }
  }, [path]);
  useEffect(() => {
    poll();
    const t = window.setInterval(poll, 1000);
    return () => window.clearInterval(t);
  }, [poll]);
  return { status, error };
}

function Feed({ title, statusPath, streamPath, offlineText, extra }: {
  title: string;
  statusPath: string;
  streamPath: string;
  offlineText: string;
  extra?: (status: FeedStatus | null) => React.ReactNode;
}) {
  const { status, error } = useStatus(statusPath);
  const [streamKey, setStreamKey] = useState(0);
  // the drone server answers even when the drone itself is out of range: link=false
  const online = status !== null && status.link !== false;
  const seen = status?.seen && Object.keys(status.seen).length
    ? Object.entries(status.seen).map(([label, n]) => `${n} ${label}`).join(", ")
    : "nothing";

  // reconnect the picture when the device comes back
  useEffect(() => {
    if (online) setStreamKey((k) => k + 1);
  }, [online]);

  return (
    <Card className="!p-3">
      <div className="mb-2 flex items-center justify-between px-1">
        <h2 className="text-xl font-semibold text-forest-800">{title}</h2>
        <span className={`flex items-center gap-1.5 text-sm ${online ? "text-forest-700" : "text-gray-500"}`}>
          <span className={`h-2.5 w-2.5 rounded-full ${online ? "bg-green-500" : "bg-gray-400"}`} />
          {online ? "live" : "offline"}
        </span>
      </div>
      <div className="relative aspect-[4/3] overflow-hidden rounded-xl bg-black">
        {online ? (
          <img
            key={streamKey}
            src={authedUrl(streamPath)}
            onError={() => window.setTimeout(() => setStreamKey((k) => k + 1), 2000)}
            alt={`${title} camera`}
            className="h-full w-full object-contain"
          />
        ) : (
          <div className="flex h-full flex-col items-center justify-center gap-1 px-6 text-center text-gray-400">
            <span>{offlineText}</span>
            {error && <span className="text-xs text-gray-500">{error}</span>}
          </div>
        )}
        {online && status?.fps != null && (
          <div className="absolute bottom-3 right-3 rounded bg-black/60 px-2 py-0.5 text-xs text-white">
            {status.vision_fps != null ? `${status.vision_fps.toFixed(0)} fps detection · ` : ""}
            {status.fps.toFixed(0)} fps camera
          </div>
        )}
      </div>
      <dl className="mt-3 grid grid-cols-[auto_1fr] gap-x-4 gap-y-1 px-1 text-sm">
        <dt className="text-gray-500">In view</dt>
        <dd className="tabular-nums">{online ? seen : "—"}</dd>
        <dt className="text-gray-500">Detector</dt>
        <dd className="truncate">{status?.detector ?? "—"}</dd>
        {extra?.(status)}
      </dl>
    </Card>
  );
}

export default function LiveView() {
  return (
    <Page title="Live view" subtitle="Rover and drone cameras with cow detection, side by side">
      <div className="grid gap-6 lg:grid-cols-2">
        <Feed
          title="Rover"
          statusPath="/api/rover/status"
          streamPath="/api/rover/stream.mjpg"
          offlineText="Rover offline"
          extra={() => (
            <>
              <dt className="text-gray-500">Controls</dt>
              <dd><Link to="/rover" className="text-forest-700 underline">Drive the rover</Link></dd>
            </>
          )}
        />
        <Feed
          title="Drone"
          statusPath="/api/drone/status"
          streamPath="/api/drone/stream.mjpg"
          offlineText="Drone camera offline (out of Wi-Fi range, or its Pi is off)"
          extra={(s) => <FlightRows f={s?.flight} />}
        />
      </div>
    </Page>
  );
}
