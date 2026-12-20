import { useCallback, useEffect, useState } from "react";
import { api, type EnvPoint, type Summary } from "./api";

export interface Air {
  temp: number;
  humidity: number | null;
  /** true: the weather outside, because the belt's own air sensor (DHT22) sends nothing. */
  outside: boolean;
}

const FRESH_S = 180; // the belt sends its air reading every 30 s
// the same place and source as the weather on the belt's display (firmware: WEATHER_AT)
const WEATHER = "https://api.open-meteo.com/v1/forecast?latitude=21.15&longitude=79.09&current=temperature_2m,relative_humidity_2m";

/** The air around an animal: from its belt, else the weather now. It is never the animal's body temperature. */
export function useAir(): (animalId: string) => Air | null {
  const [belts, setBelts] = useState<EnvPoint[]>([]);
  const [weather, setWeather] = useState<Air | null>(null);

  useEffect(() => {
    const load = () => api.get<Summary>("/api/summary").then((r) => setBelts(r.data.environment), () => undefined);
    load();
    const t = window.setInterval(load, 30_000);
    return () => window.clearInterval(t);
  }, []);

  useEffect(() => {
    const load = async () => {
      try {
        const now = (await (await fetch(WEATHER)).json()).current;
        if (typeof now?.temperature_2m === "number")
          setWeather({ temp: now.temperature_2m, humidity: now.relative_humidity_2m ?? null, outside: true });
      } catch {
        /* no internet: keep the last one */
      }
    };
    load();
    const t = window.setInterval(load, 10 * 60_000);
    return () => window.clearInterval(t);
  }, []);

  return useCallback(
    (animalId) => {
      const own = belts.find((e) => e.station_id === `${animalId}-collar` && e.temp != null && Date.now() / 1000 - e.ts < FRESH_S);
      return own ? { temp: own.temp!, humidity: own.humidity, outside: false } : weather;
    },
    [belts, weather],
  );
}

export function airText(air: Air | null): string {
  if (!air) return "—";
  const humidity = air.humidity == null ? "" : ` · ${air.humidity.toFixed(0)}%`;
  return `${air.outside ? "Outside" : "Air"} ${air.temp.toFixed(1)}°C${humidity}`;
}
