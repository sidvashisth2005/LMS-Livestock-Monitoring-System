"""Keep an MQTT client connected to the laptop while networks come and go (both Pis, the drone).

A phone hotspot gives the laptop a new address every time it restarts. The laptop announces its
broker once a second (infra/broker_beacon.py, signed with MQTT_PASSWORD); this listens for that and
moves the client to the new address within a second or two, without SSH and without restarting the
service. A dead connection is noticed within ~10 s (keepalive), then tried again every second.

    client = mqtt.Client(...); client.username_pw_set(...)
    keep_connected(client, host, port, password)      # instead of connect_async() + loop_start()
"""

import hashlib
import hmac
import ipaddress
import logging
import socket
import threading
import time

log = logging.getLogger("broker_link")

BEACON_PORT = 50506
KEEPALIVE_S = 5
CONNECT_TIMEOUT_S = 3.0
SILENT_S = 4.0  # announced every second: this long without one means the old address is gone


def beacon_port(data: bytes, ip: str, password: str) -> int | None:
    """The broker's port if `data` is a genuine announcement sent from `ip`, else None."""
    try:
        word, port, epoch, sig = data.decode("ascii").split()
        ok = word == "LMS-BROKER" and 0 < int(port) < 65536
    except ValueError:
        return None
    if not ok or not password:
        return None
    want = hmac.new(password.encode(), f"{ip}:{port}:{epoch}".encode(), hashlib.sha256).hexdigest()
    return int(port) if hmac.compare_digest(sig, want) else None


class BrokerLink(threading.Thread):
    def __init__(self, client, host: str, port: int, password: str):
        super().__init__(daemon=True)
        self.client, self.host, self.port, self.password = client, host, port, password
        self.heard = time.monotonic()  # last announcement from the address in use

    def _listen(self) -> socket.socket:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)  # several services on one Pi listen
        s.bind(("", BEACON_PORT))
        s.settimeout(1.0)
        return s

    def run(self) -> None:
        sock = None
        while True:
            try:
                sock = sock or self._listen()
                data, (ip, _) = sock.recvfrom(256)
                self.on_beacon(data, ip)
            except TimeoutError:
                continue
            except OSError as e:
                log.warning("cannot listen for the laptop (%s); trying again", e)
                if sock:
                    sock.close()
                sock = None
                time.sleep(1)
            except Exception:
                log.exception("broker link")
                time.sleep(1)

    def on_beacon(self, data: bytes, ip: str) -> None:
        port = beacon_port(data, ip, self.password)
        if port is None:
            return
        now = time.monotonic()
        if (ip, port) == (self.host, self.port):
            self.heard = now
            return
        # the laptop can be on two networks at once: stay where we are while that works
        if self.client.is_connected() and now - self.heard < SILENT_S:
            return
        log.info("laptop is at %s:%d now (was %s)", ip, port, self.host)
        self.host, self.port, self.heard = ip, port, now
        self.client.disconnect()
        self.client.loop_stop()
        # readings published with qos 1 meanwhile stay queued in the client and go out now
        self.client.connect_async(ip, port, keepalive=KEEPALIVE_S)
        self.client.loop_start()


def keep_connected(client, host: str, port: int, password: str) -> BrokerLink | None:
    """Connect in the background, retry every second, follow the laptop to a new address."""
    client.connect_timeout = CONNECT_TIMEOUT_S
    client.reconnect_delay_set(1, 1)
    client.connect_async(host, port, keepalive=KEEPALIVE_S)
    client.loop_start()
    try:
        local = ipaddress.ip_address(host).is_loopback
    except ValueError:
        local = host == "localhost"
    if local or not password:  # broker on this machine: it never moves
        return None
    link = BrokerLink(client, host, port, password)
    link.start()
    return link
