import json
from types import SimpleNamespace

import pytest

from backend.workers import ingest
from backend.workers.ingest import parse, route


def test_route_matches_wildcards():
    assert route("lms/collar/C001/vitals")[0] == "vitals"
    assert route("lms/barn/barn1/env")[0] == "env"
    assert route("lms/rover/r1/status")[0] == "rover_status"
    assert route("lms/collar/C001/other") is None


def test_topic_overrides_payload_id():
    name, m = parse("lms/collar/C009/vitals", json.dumps({"animal_id": "spoofed", "hr": 70}).encode())
    assert name == "vitals"
    assert m.animal_id == "C009"
    assert m.ts > 0  # filled when the device has no clock


@pytest.mark.parametrize(
    "payload",
    [b"not json", b"[1, 2]", json.dumps({"body_temp": 99}).encode()],
)
def test_bad_payloads_raise(payload):
    with pytest.raises(Exception):  # noqa: B017 - ValueError or ValidationError
        parse("lms/collar/C001/vitals", payload)


class _FakePipe:
    def __init__(self, fail):
        self.fail = fail

    def xadd(self, *a, **k):
        pass

    def execute(self):
        if self.fail:
            raise ingest.redis.RedisError("down")


def test_ack_is_sent_only_once_the_reading_is_stored():
    sent = []
    w = ingest.Ingest()
    w.client = SimpleNamespace(publish=lambda topic, payload, qos: sent.append((topic, payload)))
    payload = b'{"animal_id":"C001","activity":0.01,"ts":1797000000,"ack":1}'
    w.on_message(None, None, SimpleNamespace(topic="lms/collar/C001/vitals", payload=payload))
    w.on_message(None, None, SimpleNamespace(topic="lms/collar/C002/vitals", payload=b'{"animal_id":"C002"}'))
    w.r = SimpleNamespace(pipeline=lambda transaction: _FakePipe(fail=True))
    with pytest.raises(ingest.redis.RedisError):
        w.flush()
    assert sent == []
    w.r = SimpleNamespace(pipeline=lambda transaction: _FakePipe(fail=False))
    w.flush()
    assert sent == [("lms/ack/C001", "1797000000")]
    # the collar missed the answer and sends it again: answered again, not stored again
    w.on_message(None, None, SimpleNamespace(topic="lms/collar/C001/vitals", payload=payload))
    assert w.buf == []
    w.flush()
    assert len(sent) == 2
