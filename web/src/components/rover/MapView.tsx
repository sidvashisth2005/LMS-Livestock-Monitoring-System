import { useEffect, useState } from "react";
import { api } from "../../api";
import type { Seen } from "../../pages/Rover";
import { Card } from "../ui";

interface RoverMap {
  x: number;
  y: number;
  heading: number;
  size_cm: number;
  trail: [number, number][];
  obstacles: [number, number][];
  path: [number, number][];
  goal: [number, number] | null;
  belt: [number, number, number] | null;
  calibrated: boolean;
  /** Walls (dark) and free floor (light) as a picture; where it belongs in cm, as drawn here. */
  picture?: { png: string; left: number; top: number; width: number; height: number } | null;
  sonar?: number | null;
  view_deg?: number;
  beings?: { id: number; label: string; x: number; y: number; cm: number; measured: boolean; coming: boolean; age: number }[];
}

const SENSOR_CM = 12; // from the middle of the rover to the ultrasonic
const VIEW_CM = 150; // how far the camera's view is drawn

/** Top view: the rover's "ahead at home" is up. Rover x is up, y is left (cm). */
export default function MapView({ online, who }: { online: boolean; who: Seen[] }) {
  const [map, setMap] = useState<RoverMap | null>(null);

  useEffect(() => {
    if (!online) {
      setMap(null);
      return;
    }
    const load = () => api.get<RoverMap>("/api/rover/map").then((r) => setMap(r.data), () => undefined);
    load();
    const t = window.setInterval(load, 600);
    return () => window.clearInterval(t);
  }, [online]);

  if (!map) return null;
  const beings = map.beings ?? [];
  const side = VIEW_CM * Math.tan((((map.view_deg ?? 54) / 2) * Math.PI) / 180);
  const points = [...map.trail, ...map.obstacles, ...map.path, ...beings.map((b) => [b.x, b.y]), [map.x, map.y], [0, 0], map.belt ? map.belt.slice(0, 2).map((v) => Math.abs(v) + map.belt![2]) : [0, 0]];
  // in steps, so that the map does not zoom all the time
  const reach = Math.ceil((Math.max(120, ...points.flat().map(Math.abs)) + 30) / 50) * 50;
  const at = ([x, y]: number[]) => `${-y},${-x}`;
  return (
    <Card className="!p-4">
      <div className="mb-2 flex items-baseline justify-between">
        <h2 className="text-lg font-semibold text-forest-800">Map</h2>
        <span className="text-xs text-gray-500">{(reach / 50).toFixed(1)} m across</span>
      </div>
      <svg viewBox={`${-reach} ${-reach} ${2 * reach} ${2 * reach}`} className="mx-auto aspect-square w-full rounded-xl lg:max-w-[38vh] bg-gray-50" role="img" aria-label="Map of where the rover has been">
        {map.picture && (
          <image
            href={`data:image/png;base64,${map.picture.png}`}
            x={map.picture.left}
            y={map.picture.top}
            width={map.picture.width}
            height={map.picture.height}
            preserveAspectRatio="none"
            style={{ imageRendering: "pixelated" }}
          />
        )}
        <g transform={`translate(${-map.y} ${-map.x}) rotate(${-map.heading})`}>
          <path d={`M 0 0 L ${side} ${-VIEW_CM} L ${-side} ${-VIEW_CM} Z`} className="fill-sky-500/10" />
          {map.sonar != null && (
            <>
              <line y1={-SENSOR_CM} y2={-SENSOR_CM - map.sonar} strokeWidth={reach / 120} className="stroke-rose-600/70" />
              <circle cy={-SENSOR_CM - map.sonar} r={reach / 60} className="fill-rose-600" />
            </>
          )}
        </g>
        <polyline points={map.trail.map(at).join(" ")} fill="none" strokeWidth={reach / 90} className="stroke-emerald-600/60" />
        {map.path.length > 0 && (
          <polyline points={[[map.x, map.y], ...map.path].map(at).join(" ")} fill="none" strokeWidth={reach / 120} strokeDasharray={reach / 30} className="stroke-sky-600" />
        )}
        {map.belt && (
          <circle cx={-map.belt[1]} cy={-map.belt[0]} r={Math.max(12, map.belt[2])} strokeWidth={reach / 120} className="fill-amber-400/25 stroke-amber-600" />
        )}
        {beings.map((b, i) => (
          <g key={b.id} opacity={b.age > 2 ? 0.45 : 1}>
            <circle cx={-b.y} cy={-b.x} r={14} strokeWidth={reach / 100} className={b.coming ? "fill-red-500 stroke-white" : "fill-orange-400 stroke-white"} />
            <text x={-b.y} y={beings.slice(0, i).some((o) => Math.hypot(o.x - b.x, o.y - b.y) < 45) ? -b.x + 18 + reach / 14 : -b.x - 20} fontSize={reach / 14} textAnchor="middle" strokeWidth={reach / 70} paintOrder="stroke" className="fill-gray-900 stroke-white">
              {who.find((p) => p.id === b.id)?.name ?? b.label}, {b.cm} cm{b.coming ? ", coming" : ""}
            </text>
          </g>
        ))}
        <text x={0} y={0} fontSize={reach / 9} textAnchor="middle" dominantBaseline="central">⌂</text>
        <g transform={`translate(${-map.y} ${-map.x}) rotate(${-map.heading})`}>
          <path d={`M 0 ${-map.size_cm / 2} L ${map.size_cm / 3} ${map.size_cm / 2} L ${-map.size_cm / 3} ${map.size_cm / 2} Z`} fill="#1f5d43" className="stroke-white" strokeWidth={2} />
        </g>
      </svg>
      <details className="mt-2 text-xs text-gray-500">
        <summary className="cursor-pointer">What the colours mean</summary>
        Dark: walls and things, from the ultrasonic. Light: free floor. Red line: what it measures now. Round: people and
        animals, from the camera. Green: driven. Blue: planned. Yellow: the belt is probably in this circle.
        {!map.calibrated && " Press Calibrate for true distances."}
      </details>
    </Card>
  );
}
