"""The notifier goes on after Redis drops the connection, in the same process."""

import json

import redis

from backend.workers import notifier


class FlakyRedis:
    def __init__(self):
        self.rounds = iter([[{"n": 1}, None], [{"n": 2}]])

    def pubsub(self, **_):
        return self

    def subscribe(self, _channel):
        self.now = next(self.rounds)

    def listen(self):
        for a in self.now:
            if a is None:
                raise redis.TimeoutError("Timeout reading from socket")
            yield {"data": json.dumps(a)}

    def close(self):
        pass


def test_goes_on_after_a_broken_redis_connection(monkeypatch):
    monkeypatch.setattr(notifier.time, "sleep", lambda _s: None)
    got = notifier.alerts(FlakyRedis())
    assert [next(got), next(got)] == [{"n": 1}, {"n": 2}]
