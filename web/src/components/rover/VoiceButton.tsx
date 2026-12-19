import { useEffect, useRef, useState } from "react";
import { Mic } from "lucide-react";
import { api, errorText } from "../../api";
import { Card } from "../ui";

// Chrome's speech recognition; TypeScript has no types for it
interface Recognition {
  lang: string;
  interimResults: boolean;
  onresult: (e: { results: ArrayLike<ArrayLike<{ transcript: string }> & { isFinal: boolean }> }) => void;
  onerror: (e: { error: string }) => void;
  onend: () => void;
  start: () => void;
  abort: () => void;
}
type Win = Window & { SpeechRecognition?: new () => Recognition; webkitSpeechRecognition?: new () => Recognition };

const STOP = /(^|\s)(stop|halt|ruk|roko|रुक|रोक|स्टॉप)/i;
const WHY: Record<string, string> = {
  "not-allowed": "The browser may not use the microphone. Open the dashboard on localhost or its https link and allow it.",
  "no-speech": "Heard nothing.",
  network: "Speech recognition needs internet.",
};

export default function VoiceButton({ online, onDone }: { online: boolean; onDone: () => void }) {
  const [lang, setLang] = useState("hi-IN");
  const [listening, setListening] = useState(false);
  const [text, setText] = useState("");
  const rec = useRef<Recognition | null>(null);
  const Api = (window as Win).SpeechRecognition ?? (window as Win).webkitSpeechRecognition;

  useEffect(() => () => rec.current?.abort(), []);

  const send = async (said: string) => {
    try {
      const { data } = await api.post("/api/rover/voice", { text: said });
      setText(`"${said}" → ${data.say ?? "ok"}`);
      onDone();
    } catch (e) {
      setText(errorText(e));
    }
  };

  const listen = () => {
    if (!Api || listening) return;
    const r = new Api();
    rec.current = r;
    r.lang = lang;
    r.interimResults = true;
    let sent = false;
    r.onresult = (e) => {
      const last = e.results[e.results.length - 1];
      const said = last[0].transcript;
      if (sent) return;
      setText(said);
      // "stop" does not wait for the end of the sentence
      if (last.isFinal || STOP.test(said)) {
        sent = true;
        send(said);
      }
    };
    r.onerror = (e) => setText(WHY[e.error] ?? `Speech recognition: ${e.error}`);
    r.onend = () => setListening(false);
    setText("");
    setListening(true);
    r.start();
  };

  return (
    <Card>
      <div className="mb-3 flex items-center justify-between">
        <h2 className="text-xl font-semibold text-forest-800">Voice</h2>
        <select value={lang} onChange={(e) => setLang(e.target.value)} aria-label="Language" className="rounded-lg border bg-white px-2 py-1 text-sm">
          <option value="hi-IN">हिन्दी</option>
          <option value="en-IN">English</option>
        </select>
      </div>
      <button
        onClick={listen}
        disabled={!online || !Api}
        className={`flex w-full items-center justify-center gap-2 rounded-xl border px-3 py-3 text-sm transition disabled:opacity-50 ${
          listening ? "animate-pulse border-transparent bg-red-600 text-white" : "bg-white/80 text-forest-800 hover:bg-forest-100"
        }`}
      >
        <Mic className="h-5 w-5" /> {listening ? "Listening…" : "Speak"}
      </button>
      {text && <p className="mt-2 text-sm text-forest-800">{text}</p>}
      <p className="mt-2 text-xs text-gray-500">
        {Api
          ? "Try: “C001 ko dhoondho”, “mere peeche aao”, “patrol karo”, “ghar jao”, “ruko”. Chrome sends the sound to Google to write it down."
          : "This browser cannot listen. Use Chrome."}
      </p>
    </Card>
  );
}
