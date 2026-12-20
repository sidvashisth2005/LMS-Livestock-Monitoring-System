"""Send new alerts to Telegram.

    python -m backend.workers.notifier

Needs TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in .env (create a bot with @BotFather, then
message it once and read your chat id from https://api.telegram.org/bot<TOKEN>/getUpdates).
Without them it only logs. `info` alerts are not sent; the same animal+kind is sent at most
once per cooldown.

Also passes on what the rover did or saw by itself, with its photo (MQTT lms/rover/+/event), and, only
with ROVER_AUTO_ALERT=1, sends the rover to the animal of a critical alert.
"""

import base64
import json
import logging
import time
import urllib.parse
import urllib.request

import httpx
import paho.mqtt.client as mqtt
import redis
from dotenv import dotenv_values

from backend.config import CHANNEL_ALERTS, ROOT, settings
from common import topics
from common.schemas import RoverEventMsg

log = logging.getLogger("notifier")
COOLDOWN_S = 3 * 3600
ICON = {"critical": "🔴", "warning": "🟠", "info": "🔵"}


def format_alert(a: dict) -> str:
    subject = f"Cow {a['animal_id']}" if a.get("animal_id") else f"Air sensor {a.get('station_id')}"
    when = time.strftime("%d %b %H:%M", time.localtime(a["ts"]))
    return f"{ICON.get(a['severity'], '')} {subject}: {a['message']}\n{a['severity'].upper()} · {when}"


def send_telegram(text: str) -> None:
    url = f"https://api.telegram.org/bot{settings.telegram_token}/sendMessage"
    data = urllib.parse.urlencode({"chat_id": settings.telegram_chat_id, "text": text}).encode()
    with urllib.request.urlopen(url, data=data, timeout=10) as resp:
        if resp.status != 200:
            raise RuntimeError(f"telegram HTTP {resp.status}")


def send_photo(caption: str, jpeg: bytes) -> None:
    url = f"https://api.telegram.org/bot{settings.telegram_token}/sendPhoto"
    r = httpx.post(
        url,
        data={"chat_id": settings.telegram_chat_id, "caption": caption[:1000]},
        files={"photo": ("rover.jpg", jpeg, "image/jpeg")},
        timeout=20,
    )
    if r.status_code != 200:
        raise RuntimeError(f"telegram HTTP {r.status_code}")


def on_rover_event(_client, _userdata, message) -> None:
    try:
        e = RoverEventMsg.model_validate_json(message.payload)
        photo = base64.b64decode(e.photo) if e.photo else None
    except ValueError as err:
        log.warning("bad rover event: %s", err)
        return
    text = f"🤖 Rover: {e.text}\n{time.strftime('%d %b %H:%M', time.localtime(e.ts))}"
    if not (settings.telegram_token and settings.telegram_chat_id):
        log.info("(not sent) %s", e.text)
        return
    try:
        if photo:
            send_photo(text, photo)
        else:
            send_telegram(text)
        log.info("sent rover event: %s", e.text)
    except Exception as err:  # the error text must not carry the URL: it has the bot token in it
        log.error("rover event not sent: %s", type(err).__name__)


def send_rover(alert: dict) -> None:
    """ROVER_AUTO_ALERT=1: go to the animal and take a photo. The rover refuses when it cannot do it safely."""
    url = dotenv_values(ROOT / ".env").get("ROVER_URL") or settings.rover_url
    body = {"name": "find", "options": {"belt": alert["animal_id"], "reason": alert["message"]}}
    try:
        r = httpx.post(
            url.rstrip("/") + "/mission", json=body, headers={"X-Rover-Token": settings.rover_token}, timeout=5
        )
        log.info("rover sent to %s: %s", alert["animal_id"], r.text[:200])
    except httpx.HTTPError as e:
        log.error("rover not reached for %s: %s", alert["animal_id"], type(e).__name__)


def listen_to_rover() -> None:
    c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="lms-notifier", clean_session=False)
    c.username_pw_set(settings.mqtt_user, settings.mqtt_password)
    c.on_connect = lambda client, *_: client.subscribe(topics.ROVER_EVENT_SUB, qos=1)
    c.on_message = on_rover_event
    c.reconnect_delay_set(1, 1)
    c.connect_async(settings.mqtt_host, settings.mqtt_port)
    c.loop_start()


def alerts(r: redis.Redis):
    """Every alert, for ever. A broken Redis connection is opened again here: a restart of the whole
    program would forget what was sent already and send it twice."""
    sub = r.pubsub(ignore_subscribe_messages=True)
    while True:
        try:
            sub.subscribe(CHANNEL_ALERTS)
            for msg in sub.listen():
                yield json.loads(msg["data"])
        except redis.RedisError as e:
            log.warning("redis: %s; again in 1 s", e)
            sub.close()
            time.sleep(1)


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # its request lines contain the bot token
    enabled = bool(settings.telegram_token and settings.telegram_chat_id)
    if not enabled:
        log.warning("TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID not set: alerts will only be logged")
    listen_to_rover()
    last_sent: dict[tuple, float] = {}
    for a in alerts(redis.from_url(settings.redis_url)):
        if a["severity"] == "info":
            continue
        key = (a.get("animal_id") or a.get("station_id"), a["kind"])
        if time.time() - last_sent.get(key, 0) < COOLDOWN_S:
            continue
        if settings.rover_auto_alert and a["severity"] == "critical" and a.get("animal_id"):
            send_rover(a)
        text = format_alert(a)
        if enabled:
            try:
                send_telegram(text)
                last_sent[key] = time.time()
                log.info("sent: %s", text.splitlines()[0])
            except Exception as e:  # network trouble must not kill the notifier
                log.error("telegram send failed: %s", e)
        else:
            last_sent[key] = time.time()
            log.info("(not sent) %s", text.splitlines()[0])


if __name__ == "__main__":
    main()
