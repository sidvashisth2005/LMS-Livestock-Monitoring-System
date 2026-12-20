import { useEffect, useState } from "react";
import { api, authedUrl } from "../../api";
import { dateTime } from "../../format";
import { Card } from "../ui";

interface RoverEvent {
  id: number;
  ts: number;
  kind: string;
  text: string;
  photo: boolean;
}

export default function Events({ online }: { online: boolean }) {
  const [events, setEvents] = useState<RoverEvent[]>([]);

  useEffect(() => {
    if (!online) return;
    const load = () => api.get<RoverEvent[]>("/api/rover/events").then((r) => setEvents(r.data), () => undefined);
    load();
    const t = window.setInterval(load, 3000);
    return () => window.clearInterval(t);
  }, [online]);

  if (events.length === 0) return null;
  return (
    <Card>
      <h2 className="mb-3 text-xl font-semibold text-forest-800">What it saw</h2>
      <ul className="grid gap-3 sm:grid-cols-2">
        {events.slice(0, 8).map((e) => (
          <li key={e.id} className="flex gap-3 text-sm">
            {e.photo && (
              <a href={authedUrl(`/api/rover/photos/${e.id}.jpg`)} target="_blank" rel="noreferrer">
                <img src={authedUrl(`/api/rover/photos/${e.id}.jpg`)} alt="" className="h-16 w-20 rounded-lg object-cover" />
              </a>
            )}
            <div>
              <p className="text-forest-800">{e.text}</p>
              <p className="text-xs text-gray-500">{dateTime(e.ts)}</p>
            </div>
          </li>
        ))}
      </ul>
    </Card>
  );
}
