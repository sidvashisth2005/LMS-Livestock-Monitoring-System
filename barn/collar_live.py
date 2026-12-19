"""Live view of a collar on USB: every sensor reading, second by second, in the browser.

    python -m barn.collar_live                 # --port auto: first USB serial board found
    python -m barn.collar_live --port COM11 --http 8780

Then open http://localhost:8780. For bench work on the collar's sensors (pulse signal quality,
finger contact, DHT22, accelerometer) - the dashboard only gets the 5 s summaries, this page
also shows the raw pulse signal 10 times a second and a per-second table.

It turns on the firmware's `raw` stream (pulse IR, acceleration, DHT22 every 100 ms) and also
reads the 5 s vitals reports (hr, spo2, steps) and sensor found/lost messages. It holds the
serial port, so close it before flashing or running barn.serial_bridge. Readings are shown as
the collar sends them: nothing is smoothed or filled in.
"""

import argparse
import json
import logging
import re
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from barn.serial_bridge import find_port

log = logging.getLogger("collar_live")

RAW = re.compile(r"^ir:(-?\d+) g:(-?[\d.]+) air_t:(\S+) air_h:(\S+)")
KEEP_S = 300  # history kept in memory


def num(s: str) -> float | None:
    try:
        v = float(s)
    except ValueError:
        return None
    return None if v != v else v  # nan -> None


class Feed:
    """Everything read from the collar, numbered so the page can ask for what's new."""

    def __init__(self):
        self.lock = threading.Lock()
        self.seq = 0
        self.items: deque[dict] = deque()
        self.status = {"port": None, "connected": False, "raw": False, "lines": 0}

    def add(self, item: dict) -> None:
        with self.lock:
            self.seq += 1
            item["seq"] = self.seq
            self.items.append(item)
            cutoff = time.time() - KEEP_S
            while self.items and self.items[0]["t"] < cutoff:
                self.items.popleft()

    def since(self, seq: int) -> dict:
        with self.lock:
            return {"status": dict(self.status), "items": [i for i in self.items if i["seq"] > seq]}


def read_serial(feed: Feed, port_arg: str) -> None:
    import serial  # pyserial

    while True:
        port = find_port() if port_arg == "auto" else port_arg
        if not port:
            time.sleep(2)
            continue
        try:
            ser = serial.Serial()
            ser.port, ser.baudrate, ser.timeout = port, 115200, 0.5
            ser.dtr = ser.rts = False  # on NodeMCU boards RTS is wired to reset: don't reboot the collar
            ser.open()
        except serial.SerialException as e:
            log.warning("can't open %s: %s (is another program using it?)", port, e)
            feed.status.update(port=port, connected=False)
            time.sleep(2)
            continue
        log.info("reading %s", port)
        feed.status.update(port=port, connected=True, raw=False)
        last_raw = 0.0
        asked = 0.0
        try:
            while True:
                now = time.time()
                # `raw` is a toggle: ask once, and again only if no raw lines arrive
                if now - last_raw > 2 and now - asked > 3:
                    ser.write(b"raw\n")
                    asked = now
                line = ser.readline().decode("utf-8", "replace").strip()
                if not line:
                    continue
                feed.status["lines"] += 1
                t = time.time()
                m = RAW.match(line)
                if m:
                    last_raw = t
                    feed.status["raw"] = True
                    ir = int(m[1])
                    feed.add(
                        {
                            "k": "raw",
                            "t": t,
                            "ir": None if ir < 0 else ir,
                            "g": num(m[2]),
                            "temp": num(m[3]),
                            "hum": num(m[4]),
                        }
                    )
                elif line.startswith("{"):
                    try:
                        d = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if "animal_id" in d:
                        feed.add(
                            {
                                "k": "vitals",
                                "t": t,
                                **{f: d.get(f) for f in ("animal_id", "hr", "spo2", "activity", "steps", "rssi")},
                            }
                        )
                elif line.startswith(("sensor ", "wifi:", "mqtt ", "collar ")):
                    feed.add({"k": "event", "t": t, "text": line})
        except (serial.SerialException, OSError) as e:
            log.warning("lost %s: %s", port, e)
        finally:
            feed.status.update(connected=False, raw=False)
            try:
                ser.write(b"raw\n")  # leave the collar's serial output as we found it
                ser.close()
            except Exception:
                pass
        time.sleep(1)


def make_handler(feed: Feed, page: bytes):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path.startswith("/data"):
                m = re.search(r"since=(\d+)", self.path)
                body = json.dumps(feed.since(int(m[1]) if m else 0)).encode()
                ctype = "application/json"
            elif self.path in ("/", "/index.html"):
                body, ctype = page, "text/html; charset=utf-8"
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    return Handler


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", default="auto", help="serial port (COM11, /dev/ttyUSB0) or auto")
    ap.add_argument("--http", type=int, default=8780, help="web page port")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")

    feed = Feed()
    threading.Thread(target=read_serial, args=(feed, args.port), daemon=True).start()
    page = (Path(__file__).parent / "collar_live.html").read_bytes()
    # no address reuse: on Windows it lets a second program bind a port already in use, and
    # the browser then silently reaches the other program
    ThreadingHTTPServer.allow_reuse_address = False
    server = ThreadingHTTPServer(("127.0.0.1", args.http), make_handler(feed, page))
    log.info("open http://localhost:%d", args.http)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
