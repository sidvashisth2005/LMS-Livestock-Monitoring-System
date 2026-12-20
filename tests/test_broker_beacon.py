"""The announcement the Wi-Fi collar checks (firmware/collar_esp8266 pollBeacon)."""

import hashlib
import hmac
import importlib.util
from pathlib import Path

spec = importlib.util.spec_from_file_location(
    "broker_beacon", Path(__file__).resolve().parent.parent / "infra" / "broker_beacon.py"
)
beacon = importlib.util.module_from_spec(spec)
spec.loader.exec_module(beacon)


def test_packet_is_signed_over_address_port_and_time():
    word, port, epoch, sig = beacon.packet("10.0.0.5", 1883, 1_797_000_000, "secret").decode().split()
    assert (word, port, epoch) == ("LMS-BROKER", "1883", "1797000000")
    assert sig == hmac.new(b"secret", b"10.0.0.5:1883:1797000000", hashlib.sha256).hexdigest()


def test_packet_fits_the_collars_buffer():
    assert len(beacon.packet("192.168.137.100", 65535, 1_797_000_000, "x" * 64)) < 112
