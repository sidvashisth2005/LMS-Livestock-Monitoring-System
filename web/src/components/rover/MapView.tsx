import { useEffect, useState } from "react";
import { api } from "../../api";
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
}

/** Top view: the rover's "ahead at home" is up. Rover x is up, y is left (cm). */
export default function MapView({ online }: { online: boolean }) {
  const [map, setMap] = useState<RoverMap | null>(null);

  useEffect(() => {
    if (!online) {
      setMap(null);
      return;
    }
    const load = () => api.get<RoverMap>("/api/rover/map").then((r) => setMap(r.data), () => undefined);
    load();
    const t = window.setInterval(load, 1000);
    return () => window.clearInterval(t);
  }, [online]);

  if (!map) return null;
  const points = [...map.trail, ...map.obstacles, ...map.path, [map.x, map.y], [0, 0], map.belt ? map.belt.slice(0, 2).map((v) => Math.abs(v) + map.belt![2]) : [0, 0]];
  const reach = Math.max(120, ...points.flat().map(Math.abs)) + 30;
  const at = ([x, y]: number[]) => `${-y},${-x}`;
  return (
    <Card>
      <div className="mb-2 flex items-baseline justify-between">
        <h2 className="text-xl font-semibold text-forest-800">Map</h2>
        <span className="text-xs text-gray-500">{(reach / 50).toFixed(1)} m across</span>
      </div>
      <svg viewBox={`${-reach} ${-reach} ${2 * reach} ${2 * reach}`} className="aspect-square w-full rounded-xl bg-gray-50" role="img" aria-label="Map of where the rover has been">
        {map.obstacles.map(([x, y]) => (
          <rect key={`${x},${y}`} x={-y - 2.5} y={-x - 2.5} width={5} height={5} className="fill-gray-700" />
        ))}
        <polyline points={map.trail.map(at).join(" ")} fill="none" strokeWidth={reach / 90} className="stroke-emerald-600/60" />
        {map.path.length > 0 && (
          <polyline points={[[map.x, map.y], ...map.path].map(at).join(" ")} fill="none" strokeWidth={reach / 120} strokeDasharray={reach / 30} className="stroke-sky-600" />
        )}
        {map.belt && (
          <circle cx={-map.belt[1]} cy={-map.belt[0]} r={Math.max(12, map.belt[2])} strokeWidth={reach / 120} className="fill-amber-400/25 stroke-amber-600" />
        )}
        <text x={0} y={0} fontSize={reach / 9} textAnchor="middle" dominantBaseline="central">⌂</text>
        <g transform={`translate(${-map.y} ${-map.x}) rotate(${-map.heading})`}>
          <path d={`M 0 ${-map.size_cm / 2} L ${map.size_cm / 3} ${map.size_cm / 2} L ${-map.size_cm / 3} ${map.size_cm / 2} Z`} fill="#1f5d43" className="stroke-white" strokeWidth={2} />
        </g>
      </svg>
      <p className="mt-2 text-xs text-gray-500">
        Green: driven. Blue: planned. Grey: obstacles. Yellow: the belt is probably in this circle.
        {!map.calibrated && " Wheels are not calibrated, so distances are a guess."}
      </p>
    </Card>
  );
}
