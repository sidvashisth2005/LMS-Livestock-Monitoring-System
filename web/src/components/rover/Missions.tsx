import { useEffect, useState } from "react";
import { House, MapPinned, Radar, Route, ShieldCheck } from "lucide-react";
import { api, errorText } from "../../api";
import { Card } from "../ui";

export interface LastMission {
  name: string;
  result: string;
  ts: number;
}

interface Props {
  online: boolean;
  mode?: string;
  belts: Record<string, number>;
  last?: LastMission | null;
  onError: (text: string | null) => void;
  onChange: () => void;
}

/** -30 dBm is right next to it, -85 is barely heard. */
const bar = (dbm: number) => Math.max(4, Math.min(100, ((dbm + 85) / 55) * 100));

export default function Missions({ online, mode, belts, last, onError, onChange }: Props) {
  const heard = Object.entries(belts).sort((a, b) => b[1] - a[1]);
  const [belt, setBelt] = useState("C001");
  const [lookAround, setLookAround] = useState(false);
  const only = heard.length === 1 ? heard[0][0] : null;

  useEffect(() => {
    if (only) setBelt(only);
  }, [only]);

  const post = async (path: string, body?: unknown) => {
    try {
      await api.post(path, body);
      onError(null);
      onChange();
    } catch (e) {
      onError(errorText(e));
    }
  };
  const start = (name: string, options = {}) => post("/api/rover/mission", { name, options });

  const button = (name: string, Icon: typeof House, label: string, options?: object) => (
    <button
      disabled={!online}
      onClick={() => start(name, options)}
      className={`flex items-center justify-center gap-2 rounded-xl border px-2 py-3 text-sm transition disabled:opacity-50 ${
        mode === name ? "bg-forest-600 border-transparent" : "bg-white/80 text-forest-800 hover:bg-forest-100"
      }`}
    >
      <Icon className="h-5 w-5" />
      {label}
    </button>
  );

  return (
    <Card>
      <h2 className="mb-3 text-xl font-semibold text-forest-800">Missions</h2>
      <div className="flex gap-2">
        <input
          value={belt}
          onChange={(e) => setBelt(e.target.value.toUpperCase().trim())}
          aria-label="Belt to find"
          className="w-24 rounded-xl border bg-white px-3 text-sm uppercase"
        />
        <div className="flex-1 [&>button]:w-full">{button("find", Radar, "Find this belt", { belt })}</div>
      </div>
      <div className="mt-2 space-y-1">
        {heard.map(([id, dbm]) => (
          <button key={id} onClick={() => setBelt(id)} className="flex w-full items-center gap-2 text-xs text-gray-600">
            <span className="w-12 text-left font-medium">{id}</span>
            <span className="h-2 flex-1 overflow-hidden rounded bg-gray-200">
              <span className="block h-full bg-emerald-600" style={{ width: `${bar(dbm)}%` }} />
            </span>
            <span className="w-16 text-right tabular-nums">{dbm.toFixed(0)} dBm</span>
          </button>
        ))}
        {online && heard.length === 0 && <p className="text-xs text-gray-500">No belt heard nearby.</p>}
      </div>
      <div className="mt-3 grid grid-cols-2 gap-2">
        {button("patrol", Route, "Patrol + count")}
        {button("guard", ShieldCheck, "Guard", { look_around: lookAround })}
        {button("home", House, "Go home")}
        <button
          disabled={!online}
          onClick={() => post("/api/rover/home")}
          className="flex items-center justify-center gap-2 rounded-xl border bg-white/80 px-2 py-3 text-sm text-forest-800 hover:bg-forest-100 disabled:opacity-50"
        >
          <MapPinned className="h-5 w-5" /> Set home here
        </button>
      </div>
      <label className="mt-2 flex items-center gap-2 text-xs text-gray-600">
        <input type="checkbox" checked={lookAround} onChange={(e) => setLookAround(e.target.checked)} />
        Guard turns to look around
      </label>
      {last && <p className="mt-2 text-sm text-forest-800">Last {last.name}: {last.result}</p>}
      <p className="mt-2 text-xs text-gray-500">
        Patrol: put it in the middle of an empty 5 × 5 ft square. Home is found by counting wheel turns, so it is a little
        off. Belt signal tells how near, not where, so finding takes a minute or more. Nothing watches behind the rover.
      </p>
    </Card>
  );
}
