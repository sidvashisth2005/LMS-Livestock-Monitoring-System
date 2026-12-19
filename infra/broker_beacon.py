"""Tell the Wi-Fi collars and the Pis where this laptop's MQTT broker is. run_all.ps1 starts it.

    .venv/Scripts/python infra/broker_beacon.py

Phone hotspots give the laptop a new address every time they restart, which used to leave the
collar sending to the old one until someone changed it over USB. Every second, while the broker
answers, this broadcasts one UDP packet (port 50506) on each network the laptop is on:

    LMS-BROKER <port> <unix time> <HMAC-SHA256 of "<laptop ip>:<port>:<unix time>", hex>

The collar (firmware/collar_esp8266) and the Pis (common/broker_link.py) take the address the
packet came from, check the HMAC (its key is MQTT_PASSWORD), and connect there. The time sets the
collar's clock, which it needs to date the readings it kept while the laptop was away. The HMAC is
there so nobody else on the Wi-Fi can send them to their own broker. Only outgoing packets, so Windows Firewall needs no
extra rule.
"""

import hashlib
import hmac
import ipaddress
import os
import socket
import sys
import time
from pathlib import Path

from dotenv import load_dotenv

BEACON_PORT = 50506
EVERY_S = 1
CHECK_S = 5  # each look at the broker is one connection in its log


def packet(ip: str, port: int, epoch: int, password: str) -> bytes:
    sig = hmac.new(password.encode(), f"{ip}:{port}:{epoch}".encode(), hashlib.sha256).hexdigest()
    return f"LMS-BROKER {port} {epoch} {sig}".encode()


def lan_addresses() -> list[str]:
    """This laptop's private IPv4 addresses (not loopback, link-local or Tailscale)."""
    ips = {info[4][0] for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)}
    lan = [ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")]
    return sorted(ip for ip in ips if any(ipaddress.ip_address(ip) in n for n in lan))


def broker_up(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=2):
            return True
    except OSError:
        return False


def main() -> None:
    load_dotenv(Path(__file__).resolve().parent.parent / ".env")
    password = os.environ.get("MQTT_PASSWORD", "")
    port = int(os.environ.get("MQTT_PORT") or 1883)
    if not password:
        sys.exit("MQTT_PASSWORD is not set in .env")
    told, up, checked = None, False, 0.0
    while True:
        if not up or time.monotonic() - checked >= CHECK_S:
            up, checked = broker_up(port), time.monotonic()
        ips = lan_addresses() if up else []
        for ip in ips:
            try:
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                    s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                    s.bind((ip, 0))  # send it out on this network, from this address
                    s.sendto(packet(ip, port, int(time.time()), password), ("255.255.255.255", BEACON_PORT))
            except OSError as e:
                print(f"broadcast from {ip}: {e}", flush=True)
        if ips != told:
            told = ips
            print(f"{time.strftime('%H:%M:%S')} broker at {', '.join(ips) or 'none (not running?)'}", flush=True)
        time.sleep(EVERY_S)


if __name__ == "__main__":
    main()
