// LMS cattle collar firmware for ESP8266 (ESPresso Lite V2 / ESP-WROOM-02, NodeMCU).
//
// Every REPORT_SECONDS one JSON reading matching common/schemas.py VitalsMsg goes to
// lms/collar/<id>/vitals:
//   {"animal_id":"C001","hr":72,"spo2":98,"body_temp":null,"activity":0.041,"steps":3,"battery":null,"rssi":-61}
// Every ENV_SECONDS the DHT22 air reading goes to lms/barn/<id>-collar/env as an EnvMsg, so the
// dashboard's Environment page shows the air right at the animal (heat stress / THI).
// A sensor that is missing or has no valid reading sends null - never a made-up value.
// hr/spo2 come from a MAX30102 (src/ppg.cpp, 4 s window) and are sent only when steady (updatePulse).
// body_temp comes from an optional DS18B20 probe against the skin; the DHT22 only measures the air.
//
// Readings wait in memory (about an hour) while the laptop can't be reached, each with the time it
// was taken, and are dropped only once the backend confirms them (see "store and forward").
//
// Every reading is also printed as a JSON line on USB serial, so the collar works on a cable
// without Wi-Fi: `python -m barn.serial_bridge --port COM12` forwards the lines to MQTT.
//
// On Wi-Fi the collar also serves its own page at http://<its ip>/ (the OLED shows the address; also
// http://belt-c001.local), so any phone or laptop on that network sees live readings without the
// backend. The laptop's address is found by itself from infra/broker_beacon.py.
//
// Sensors: GY-521 (any MPU6050-family chip, via LmsImu), MAX30102 and the SSD1306 OLED share I2C;
// DHT22 on its own pin. Everything is optional and detected at boot (`scan` lists I2C).
// The GPIO13 button turns the OLED off/on (saves ~20 mA).

#include <Arduino.h>
#include <ArduinoJson.h>
#include <algorithm>
#include <DHT.h>
#include <DallasTemperature.h>
#include <ESP8266WebServer.h>
#include <ESP8266WiFi.h>
#include <ESP8266mDNS.h>
#include <LittleFS.h>
#include <LmsImu.h>
#include <OneWire.h>
#include <PubSubClient.h>
#include <SSD1306Wire.h>
#include <WiFiUdp.h>
#include <Wire.h>
#include <bearssl/bearssl_hmac.h>

#include "ppg.h"
#include "web_page.h"

#if __has_include("lms_config.h")
#include "lms_config.h"
#else
#include "lms_config.example.h"
#warning "Using lms_config.example.h defaults - set Wi-Fi/MQTT over serial (type help) or create lms_config.h"
#endif

#ifndef PIN_ONEWIRE  // an older lms_config.h
#define PIN_ONEWIRE 14
#endif

// ---------------------------------------------------------------- settings (LittleFS)
struct Settings {
  String id, ssid, pass, mqttHost, mqttUser, mqttPass;
  uint16_t mqttPort;
} cfg;

static const char* CFG_FILE = "/lms.cfg";
static const char* HELP =
    "commands (settings are saved; type reboot to apply):\n"
    "  show                     current settings and sensors\n"
    "  id C002                  animal id\n"
    "  ssid My Hotspot          Wi-Fi name (spaces allowed, 2.4 GHz only)\n"
    "  pass secret123           Wi-Fi password\n"
    "  mqtt 192.168.1.20 [1883] laptop/Pi running Mosquitto\n"
    "  user lms | mqttpass xyz  MQTT login (same as MQTT_* in the repo .env)\n"
    "  scan                     list I2C devices (wiring check)\n"
    "  scanall                  try every SDA/SCL pin pair (find which pins a device is on)\n"
    "  lines                    is a powered I2C module really wired to SDA and SCL?\n"
    "  msg Hello | fill         big text / all-white OLED for 10 s (display test)\n"
    "  raw                      stream pulse IR + acceleration + DHT22 (again to stop)\n"
    "  factory                  forget saved settings\n"
    "  reboot";

void settingsLoad() {
  cfg = {ANIMAL_ID, WIFI_SSID, WIFI_PASSWORD, MQTT_HOST, MQTT_USER, MQTT_PASSWORD, MQTT_PORT};
  File f = LittleFS.open(CFG_FILE, "r");
  if (!f) return;
  while (f.available()) {
    String line = f.readStringUntil('\n');
    int eq = line.indexOf('=');
    if (eq < 1) continue;
    String k = line.substring(0, eq), v = line.substring(eq + 1);
    if (k == "id") cfg.id = v;
    else if (k == "ssid") cfg.ssid = v;
    else if (k == "pass") cfg.pass = v;
    else if (k == "mhost") cfg.mqttHost = v;
    else if (k == "mport") cfg.mqttPort = v.toInt();
    else if (k == "muser") cfg.mqttUser = v;
    else if (k == "mpass") cfg.mqttPass = v;
  }
  f.close();
}

bool settingsSave() {
  File f = LittleFS.open(CFG_FILE, "w");
  if (!f) return false;
  f.printf("id=%s\nssid=%s\npass=%s\nmhost=%s\nmport=%u\nmuser=%s\nmpass=%s\n", cfg.id.c_str(), cfg.ssid.c_str(),
           cfg.pass.c_str(), cfg.mqttHost.c_str(), cfg.mqttPort, cfg.mqttUser.c_str(), cfg.mqttPass.c_str());
  f.close();
  return true;
}

// ---------------------------------------------------------------- sensors
LmsImu imu;
LmsActivity act;
DHT dht(PIN_DHT, DHT22);
OneWire oneWire(PIN_ONEWIRE);
DallasTemperature thermo(&oneWire);
bool haveThermo = false;
float bodyT = NAN;  // NAN also when the probe reads outside 25-45 C (not against an animal)
SSD1306Wire* oled = nullptr;
bool haveImu = false, havePpg = false, haveOled = false, oledOn = true, rawMode = false;
float lastG = 0, airT = NAN, airH = NAN;
int32_t hr = 0, spo2 = 0;
bool hrOk = false, spo2Ok = false;
float lastActivity = NAN;  // mean movement of the last report, for the web page
uint32_t lastImu = 0, lastRaw = 0, lastDht = 0, lastDhtOk = 0, lastReport = 0, lastEnv = 0, lastOled = 0;
uint32_t stepsTotal = 0;  // since boot, for the OLED (act.steps restarts every report)
uint8_t imuBad = 0;       // accelerometer reads in a row that failed or gave 0 g (chip asleep)

bool i2cPresent(uint8_t a) {
  Wire.beginTransmission(a);
  return Wire.endTransmission() == 0;
}

void i2cScan() {
  int found = 0;
  for (uint8_t a = 1; a < 127; a++) {
    if (!i2cPresent(a)) continue;
    found++;
    Serial.printf("  0x%02X  %s\n", a,
                  a == 0x68 || a == 0x69   ? "MPU6050-family accelerometer (GY-521)"
                  : a == 0x3C || a == 0x3D ? "OLED display"
                  : a == 0x57              ? "pulse sensor (MAX3010x / DFRobot)"
                                           : "unknown");
  }
  if (!found) Serial.printf("  nothing on I2C: check SDA=%d SCL=%d, 3.3V and GND (try scanall)\n", PIN_SDA, PIN_SCL);
}

// `scanall`: try every SDA/SCL pin pair, for boards whose I2C pins are not the usual 4/5.
// Restores the configured pins afterwards.
void i2cScanAll() {
  // not 0/2/15 (boot-mode pins: driving them hung the scan) nor 1/3 (USB serial)
  const uint8_t pins[] = {4, 5, 12, 13, 14};
  int hits = 0;
  Serial.println("  scanning pin pairs...");
  for (uint8_t sda : pins) {
    for (uint8_t scl : pins) {
      if (sda == scl) continue;
      Wire.begin(sda, scl);
      Wire.setClockStretchLimit(2000);  // a wrong pair must not stall the bus
      for (uint8_t a = 8; a < 120; a++) {
        yield();  // keep the watchdog fed
        if (!i2cPresent(a)) continue;
        Serial.printf("  SDA=%u SCL=%u -> 0x%02X\n", sda, scl, a);
        hits++;
      }
    }
  }
  Wire.begin(PIN_SDA, PIN_SCL);
  if (!hits) Serial.println("  no I2C device on any pin pair: check the device's power (3V3/GND)");
}

// `lines`: is anything with pull-ups (every I2C module has them) really on SDA/SCL? Pull the pin
// low, let go, and read it back: a connected, powered module pulls it HIGH within microseconds;
// a broken wire or unpowered module leaves it LOW. Tells which of the two wires is the problem.
void i2cLineTest() {
  const uint8_t pins[2] = {PIN_SDA, PIN_SCL};
  const char* names[2] = {"SDA", "SCL"};
  for (uint8_t i = 0; i < 2; i++) {
    pinMode(pins[i], OUTPUT);
    digitalWrite(pins[i], LOW);
    delayMicroseconds(100);
    pinMode(pins[i], INPUT);  // no internal pull-up: only the module's resistors can raise it
    delayMicroseconds(30);
    bool high = digitalRead(pins[i]);
    Serial.printf("  %s (GPIO%u): %s\n", names[i], pins[i],
                  high ? "HIGH - module connected and powered" : "LOW - wire not reaching / module unpowered");
  }
  Wire.begin(PIN_SDA, PIN_SCL);
  Wire.setClock(100000);
}

// Every second: start any I2C sensor that has just been plugged in, and drop any that stopped
// answering, so wiring can change without a reboot. Changes are printed on serial.
void checkSensors() {
  if (haveImu && !i2cPresent(imu.addr)) {
    haveImu = false;
    Serial.println("sensor lost: accelerometer (GY-521)");
  } else if (!haveImu) {
    imu.addr = 0;  // begin() only searches when no address is set
    if ((haveImu = imu.begin(Wire))) imuBad = 0;
    if (haveImu) Serial.printf("sensor found: accelerometer at 0x%02X (id 0x%02X)\n", imu.addr, imu.whoami);
  }

  // A loose wire can reset a sensor for a moment: it still answers on I2C but has gone back to
  // its idle state (accelerometer asleep reading 0 g, pulse sensor not sampling). Wake it up.
  // Counted in reads, not seconds, so a loop held up by Wi-Fi/MQTT doesn't look like a dead sensor.
  if (haveImu && imuBad >= 25) {  // half a second of bad reads at 50 Hz
    imuBad = 0;
    uint8_t a = imu.addr;
    imu.addr = 0;
    if (imu.begin(Wire)) Serial.println("sensor restarted: accelerometer (25 bad reads in a row)");
    else imu.addr = a;  // not answering: the check above drops it next second
  }

  if (havePpg && !i2cPresent(0x57)) {
    havePpg = false;
    ppgStop();
    hrOk = spo2Ok = false;
    Serial.println("sensor lost: pulse sensor (MAX30102)");
  } else if (havePpg && ppgStalled()) {
    if (ppgBegin()) Serial.println("sensor restarted: pulse sensor (no samples for 1 s), readings in ~4 s");
    hrOk = spo2Ok = false;
  } else if (!havePpg && i2cPresent(0x57)) {
    if ((havePpg = ppgBegin())) Serial.println("sensor found: pulse sensor (MAX30102), readings in ~4 s");
  }

  uint8_t oledAddr = i2cPresent(0x3C) ? 0x3C : i2cPresent(0x3D) ? 0x3D : 0;
  if (haveOled && !oledAddr) {
    haveOled = false;
    Serial.println("sensor lost: OLED");
  } else if (!haveOled && oledAddr) {
    // the library defaults to 700 kHz, too fast for jumper wires shared with the IMU/PPG
    if (!oled) oled = new SSD1306Wire(oledAddr, PIN_SDA, PIN_SCL, GEOMETRY_128_64, I2C_ONE, 100000);
    if ((haveOled = oled->init())) {  // init again: a re-plugged display has lost its settings
      oled->flipScreenVertically();
      Serial.println("sensor found: OLED");
    }
  }
}

// DS18B20: read the last conversion, then start the next one without waiting for it (750 ms).
void pollThermo() {
  static uint32_t last = 0;
  static uint8_t bad = 0;
  if (millis() - last < 2000) return;
  last = millis();
  if (!haveThermo) {
    thermo.begin();  // looks for a probe, so one can be plugged in at any time
    if (!(haveThermo = thermo.getDeviceCount() > 0)) return;
    thermo.setWaitForConversion(false);
    bad = 0;
    Serial.println("sensor found: body temperature probe (DS18B20)");
  } else {
    float t = thermo.getTempCByIndex(0);
    if (t == DEVICE_DISCONNECTED_C) {
      if (++bad >= 3) {
        haveThermo = false;
        bodyT = NAN;
        Serial.println("sensor lost: body temperature probe (DS18B20)");
        return;
      }
    } else {
      bad = 0;
      bodyT = t > 25 && t < 45 ? t : NAN;  // also drops the probe's 85 C power-on value
    }
  }
  thermo.requestTemperatures();
}

// Once a second run the pulse algorithm on the last 4 s. It returns wild numbers while the sensor
// moves on the skin, so a value counts only when at least 3 of the last 5 results exist and agree;
// the median of those is used. Otherwise there is no reading.
struct Steady {
  int16_t v[5] = {0};
  uint8_t i = 0;
  void add(bool ok, int32_t x) {
    v[i] = ok ? x : 0;
    i = (i + 1) % 5;
  }
  bool get(int32_t maxSpread, int32_t& out) const {
    int16_t s[5];
    uint8_t n = 0;
    for (int16_t x : v)
      if (x > 0) s[n++] = x;
    if (n < 3) return false;
    std::sort(s, s + n);
    if (s[n - 1] - s[0] > maxSpread) return false;
    out = s[n / 2];
    return true;
  }
};

void updatePulse() {
  static Steady hrS, spS;
  static uint32_t last = 0;
  if (millis() - last < 1000) return;
  last = millis();
  int32_t h, o;
  bool hOk, oOk;
  ppgResult(h, hOk, o, oOk);
  hrS.add(hOk, h);
  spS.add(oOk, o);
  hrOk = hrS.get(15, hr);
  spo2Ok = spS.get(4, spo2);
}

void setupSensors() {
  Wire.begin(PIN_SDA, PIN_SCL);
  Wire.setClock(100000);  // 100 kHz: long jumper wires + several devices; faster gave ghost addresses
  checkSensors();
  dht.begin();
  Serial.printf("collar %s  max30102:%s  imu:%s", cfg.id.c_str(), havePpg ? "yes" : "no", haveImu ? "yes" : "no");
  if (haveImu) Serial.printf(" (0x%02X id 0x%02X)", imu.addr, imu.whoami);
  Serial.printf("  oled:%s  dht22: first read in 2 s\n", haveOled ? "yes" : "no");
}

void sampleSensors() {
  ppgSample();
  uint32_t now = millis();
  static uint32_t lastCheck = 0;
  if (now - lastCheck >= 1000) {
    lastCheck = now;
    checkSensors();
  }
  updatePulse();
  pollThermo();
  if (haveImu && now - lastImu >= 20) {  // 50 Hz
    lastImu = now;
    float g;
    if (imu.readG(g) && g > 0.2f && g < 4.0f) {  // 0 g = chip asleep after a power blip: skip
      lastG = g;
      imuBad = 0;
      act.add(g, now);
    } else if (imuBad < 255) {
      imuBad++;
    }
  }
  // The DHT22 can't be read faster than every 2 s (the library returns its last result if asked
  // sooner), so it is checked every 2.1 s and counted as missing after 3 failed reads.
  if (now - lastDht >= 2100) {
    lastDht = now;
    float t = dht.readTemperature(), h = dht.readHumidity();
    if (!isnan(t) && !isnan(h)) {
      if (isnan(airT)) Serial.println("sensor found: DHT22");
      airT = t;
      airH = h;
      lastDhtOk = now;
    }
  }
  if (!isnan(airT) && now - lastDhtOk > 6500) {
    airT = airH = NAN;
    Serial.println("sensor lost: DHT22");
  }
  if (rawMode && now - lastRaw >= 100) {
    lastRaw = now;
    Serial.printf("ir:%ld g:%.3f air_t:%.1f air_h:%.1f\n", ppgRaw(), lastG, airT, airH);
  }
}

// ---------------------------------------------------------------- Wi-Fi + MQTT
WiFiClient net;
PubSubClient mqtt(net);
String topicVitals, topicEnv, ackVitals, ackEnv;
uint32_t lastWifiTry = 0, lastMqttTry = 0;
uint8_t mqttFails = 0;
bool wifiStarted = false, wifiAnnounced = false;

// The laptop announces its broker by UDP broadcast (infra/broker_beacon.py), because a phone
// hotspot gives it a new address on every restart. Signed with the MQTT password, so nobody else
// on the Wi-Fi can point the collar (and its login) at their own broker.
static const uint16_t BEACON_PORT = 50506;
WiFiUDP beacon;
uint32_t lastBeacon = 0;     // from any address of the laptop
uint32_t lastHostBeacon = 0;  // from the address in use
static const uint32_t BEACON_SILENT_MS = 4000;  // it comes every second
bool storeEmpty();
bool hostChanged = false;  // save the new address once a connection there has worked

// The collar has no clock of its own: the time comes from the laptop's announcement, or from the
// internet if the Wi-Fi has it. Whole seconds; 0 = not known yet.
uint32_t baseEpoch = 0, baseMs = 0;

void setClock(uint32_t epoch) {
  if (epoch < 1700000000UL) return;
  baseEpoch = epoch;
  baseMs = millis();
}

uint32_t epochAt(uint32_t ms) {  // Unix time of a millis() value, before or after the sync
  int32_t d = (int32_t)(ms - baseMs);
  return baseEpoch + (d >= 0 ? d / 1000 : -((999 - d) / 1000));
}

bool beaconSigOk(const String& signedText, const char* hex) {
  if (cfg.mqttPass.isEmpty() || strlen(hex) != 64) return false;
  br_hmac_key_context key;
  br_hmac_context ctx;
  uint8_t mac[32];
  br_hmac_key_init(&key, &br_sha256_vtable, cfg.mqttPass.c_str(), cfg.mqttPass.length());
  br_hmac_init(&ctx, &key, 0);
  br_hmac_update(&ctx, signedText.c_str(), signedText.length());
  br_hmac_out(&ctx, mac);
  uint8_t diff = 0;
  for (uint8_t i = 0; i < 32; i++) {
    char b[3];
    snprintf(b, sizeof(b), "%02x", mac[i]);
    diff |= (b[0] ^ hex[2 * i]) | (b[1] ^ hex[2 * i + 1]);
  }
  return diff == 0;
}

void pollBeacon() {
  if (beacon.parsePacket() <= 0) return;
  char buf[112];
  int n = beacon.read(buf, sizeof(buf) - 1);
  if (n <= 0) return;
  buf[n] = 0;
  unsigned port;
  unsigned long epoch;
  char sig[65];
  if (sscanf(buf, "LMS-BROKER %u %lu %64s", &port, &epoch, sig) != 3 || !port || port > 65535) return;
  String ip = beacon.remoteIP().toString();
  if (!beaconSigOk(ip + ":" + String(port) + ":" + String(epoch), sig)) return;
  lastBeacon = millis();
  // the crystal drifts ~2 s a day; correct it only while nothing is waiting, so the stored readings
  // keep the times they would be sent with
  if (!baseEpoch || (storeEmpty() && abs((int32_t)(epoch - epochAt(millis()))) > 2)) setClock(epoch);
  if (ip == cfg.mqttHost && port == cfg.mqttPort) {
    lastHostBeacon = millis();
    return;
  }
  // The laptop can be on two networks at once: stay where we are while that address still works. One
  // that went silent is dead even if the connection has not noticed yet.
  if (!mqtt.connected() || millis() - lastHostBeacon > BEACON_SILENT_MS) {
    if (mqtt.connected()) net.abort();
    Serial.printf("mqtt: laptop found at %s:%u (was %s)\n", ip.c_str(), port, cfg.mqttHost.c_str());
    cfg.mqttHost = ip;
    cfg.mqttPort = port;
    hostChanged = true;
    lastHostBeacon = millis();
    mqttFails = 0;
    lastMqttTry = millis() - 30000;  // try it now
  }
}

// ---------------------------------------------------------------- web page
ESP8266WebServer web(80);
uint16_t storeCount();

void webData() {
  JsonDocument doc;
  doc["id"] = cfg.id;
  doc["uptime_s"] = millis() / 1000;
  doc["pulse_sensor"] = havePpg;
  doc["contact"] = havePpg && ppgRaw() > 50000;  // same limit as ppgResult()
  if (hrOk) doc["hr"] = hr;
  else doc["hr"] = nullptr;
  if (spo2Ok) doc["spo2"] = spo2;
  else doc["spo2"] = nullptr;
  if (havePpg) doc["ir"] = ppgRaw();
  else doc["ir"] = nullptr;
  doc["temp_probe"] = haveThermo;
  if (!isnan(bodyT)) doc["body_temp"] = roundf(bodyT * 10) / 10;
  else doc["body_temp"] = nullptr;
  if (!isnan(airT)) doc["air_temp"] = roundf(airT * 10) / 10;
  else doc["air_temp"] = nullptr;
  if (!isnan(airH)) doc["humidity"] = roundf(airH * 10) / 10;
  else doc["humidity"] = nullptr;
  if (haveImu) doc["steps"] = stepsTotal + act.steps;
  else doc["steps"] = nullptr;
  if (haveImu && !isnan(lastActivity)) doc["activity"] = roundf(lastActivity * 1000) / 1000;
  else doc["activity"] = nullptr;
  if (haveImu) doc["g"] = roundf(lastG * 1000) / 1000;
  else doc["g"] = nullptr;
  doc["rssi"] = WiFi.RSSI();
  doc["laptop"] = cfg.mqttHost;
  doc["laptop_connected"] = mqtt.connected();
  doc["waiting"] = storeCount();
  String out;
  serializeJson(doc, out);
  web.sendHeader("Cache-Control", "no-store");
  web.send(200, "application/json", out);
}

void setupWeb() {
  web.on("/", []() { web.send_P(200, "text/html; charset=utf-8", WEB_PAGE); });
  web.on("/data", webData);
  web.onNotFound([]() { web.send(404, "text/plain", "not found"); });
  web.begin();
}

// The rover finds this belt by how strong its signal is (rover/belt_radio.py), so the belt also sends
// out a network name of its own, LMS-<id>. Nobody can join it: the password is random and never shown.
// It is always on the hotspot's channel (the chip has one radio), which is where the rover listens.
void startLocator() {
  static bool up = false;
  if (up) return;
  char key[33];
  for (uint8_t i = 0; i < 4; i++) snprintf(key + 8 * i, 9, "%08x", (unsigned)ESP.random());
  up = WiFi.softAP("LMS-" + cfg.id, key, WiFi.channel(), 0, 1);
  Serial.printf("locator: %s on channel %d\n", up ? "on" : "failed", WiFi.channel());
}

void startWifi() {
  if (cfg.ssid.isEmpty()) return;
  WiFi.persistent(false);
  // not WIFI_AP_STA here: that would put up an open network until startLocator() has set the password
  if (!(WiFi.getMode() & WIFI_AP)) WiFi.mode(WIFI_STA);
  WiFi.setSleepMode(WIFI_NONE_SLEEP);  // answer the web page at once and hear every broadcast
  WiFi.hostname("lms-collar-" + cfg.id);  // shown in the hotspot's device list instead of the MAC
  WiFi.begin(cfg.ssid.c_str(), cfg.pass.c_str());
  wifiStarted = true;
  lastWifiTry = millis();
  Serial.printf("wifi: connecting to \"%s\"\n", cfg.ssid.c_str());
}

void maintainNet() {
  if (cfg.ssid.isEmpty()) return;
  if (WiFi.status() != WL_CONNECTED) {
    wifiAnnounced = false;
    static uint32_t lastWhy = 0;
    if (wifiStarted && millis() - lastWhy > 5000) {  // say why, so a failed join is obvious
      lastWhy = millis();
      wl_status_t st = WiFi.status();
      Serial.printf("wifi: not connected (%d %s)\n", st,
                    st == WL_NO_SSID_AVAIL     ? "network not found - 2.4 GHz? name right?"
                    : st == WL_WRONG_PASSWORD  ? "wrong password"
                    : st == WL_CONNECT_FAILED  ? "connect failed - hotspot full or rejected"
                    : st == WL_DISCONNECTED    ? "still trying"
                    : st == WL_CONNECTION_LOST ? "connection lost"
                                               : "idle");
    }
    // not in the air: search again at once. Otherwise a join may be under way: give it time.
    uint32_t wait = WiFi.status() == WL_NO_SSID_AVAIL ? 1000 : 12000;
    if (!wifiStarted || millis() - lastWifiTry > wait) startWifi();
    return;
  }
  if (!wifiAnnounced) {
    wifiAnnounced = true;
    Serial.printf("wifi: connected, ip %s, rssi %d dBm\n", WiFi.localIP().toString().c_str(), WiFi.RSSI());
    startLocator();
    String name = "belt-" + cfg.id;
    name.toLowerCase();
    MDNS.close();
    if (MDNS.begin(name)) MDNS.addService("http", "tcp", 80);
    beacon.stop();
    beacon.begin(BEACON_PORT);
    Serial.printf("web: open http://%s on any phone or laptop on this Wi-Fi\n", WiFi.localIP().toString().c_str());
  }
  MDNS.update();
  web.handleClient();
  pollBeacon();
  // A try at a laptop that isn't there stalls the loop up to 1.5 s and costs pulse samples, so
  // without its beacon only try every 10 s. With it every second, slower if that keeps failing
  // (wrong password, port blocked).
  bool heard = lastBeacon && millis() - lastBeacon < BEACON_SILENT_MS;
  uint32_t wait = !heard ? 10000 : mqttFails < 10 ? 1000 : 5000;
  if (!mqtt.connected() && millis() - lastMqttTry >= wait) {
    mqtt.setServer(cfg.mqttHost.c_str(), cfg.mqttPort);
    String cid = "lms-collar-" + cfg.id;
    bool ok = mqtt.connect(cid.c_str(), cfg.mqttUser.c_str(), cfg.mqttPass.c_str());
    lastMqttTry = millis();
    mqttFails = ok ? 0 : min(mqttFails + 1, 200);
    Serial.printf("mqtt %s:%u %s", cfg.mqttHost.c_str(), cfg.mqttPort, ok ? "connected\n" : "failed");
    if (!ok) Serial.printf(" rc=%d (4/5 = wrong user/password, -2 = host unreachable or port 1883 blocked)\n",
                           mqtt.state());
    if (ok) {
      mqtt.subscribe(ackVitals.c_str());
      mqtt.subscribe(ackEnv.c_str());
      if (hostChanged) hostChanged = !settingsSave();
    }
  }
  mqtt.loop();
}

// ---------------------------------------------------------------- store and forward
// Every reading goes into this ring first. While the laptop is unreachable they wait here; once it
// is back they go out oldest first with the time they were taken. Each asks for an "ack": the
// backend's ingest worker answers with the reading's time on lms/ack/<id> once it is stored, and
// only then is it removed here. (The broker confirming it would not do: after the laptop starts, the
// broker is up before ingest listens.) At worst a reading whose ack got lost is stored twice; none
// are lost until the ring is full (then the oldest go first) or the collar loses power.
struct Reading {
  uint32_t ms;
  int16_t temp10;    // vitals: body temperature, env: air temperature; x10
  uint16_t x;        // vitals: activity in 0.1 mg, env: humidity x10
  int16_t steps;     // -1 = no accelerometer
  uint8_t hr, spo2;  // 0 = no reading
  int8_t rssi;       // 0 = not on Wi-Fi
  bool env;
};
static const int16_t NO_TEMP = INT16_MIN;
static const uint16_t NO_X = UINT16_MAX;
static const uint16_t STORE_N = 840;  // ~1 h: 12 vitals + 2 air readings a minute
static const uint8_t IN_FLIGHT = 6;   // sent and not confirmed yet
Reading store[STORE_N];
uint16_t storeTail = 0, storeLen = 0, storeSent = 0;  // oldest, how many, how many of them are sent
uint32_t lastAck = 0, mqttSince = 0, storeLost = 0;

bool storeEmpty() { return storeLen == 0; }
uint16_t storeCount() { return storeLen; }

void storeDrop() {  // the oldest
  storeTail = (storeTail + 1) % STORE_N;
  storeLen--;
  if (storeSent) storeSent--;
}

void storeAdd(const Reading& r) {
  if (storeLen == STORE_N) {
    storeDrop();
    storeLost++;
  }
  store[(storeTail + storeLen) % STORE_N] = r;
  storeLen++;
}

size_t toJson(const Reading& r, bool withTime, char* out, size_t size) {
  JsonDocument doc;
  if (r.env) {
    doc["station_id"] = cfg.id + "-collar";
    doc["temp"] = r.temp10 / 10.0;
    doc["humidity"] = r.x / 10.0;
    doc["pressure"] = nullptr;
  } else {
    doc["animal_id"] = cfg.id;
    if (r.hr) doc["hr"] = r.hr;
    else doc["hr"] = nullptr;
    if (r.spo2) doc["spo2"] = r.spo2;
    else doc["spo2"] = nullptr;
    if (r.temp10 != NO_TEMP) doc["body_temp"] = r.temp10 / 10.0;
    else doc["body_temp"] = nullptr;
    if (r.x != NO_X) doc["activity"] = r.x / 10000.0;
    else doc["activity"] = nullptr;
    if (r.steps >= 0) doc["steps"] = r.steps;
    else doc["steps"] = nullptr;
    doc["battery"] = nullptr;  // no battery divider wired
    if (r.rssi) doc["rssi"] = r.rssi;
  }
  if (withTime) {
    doc["ts"] = epochAt(r.ms);
    doc["ack"] = 1;
  }
  return serializeJson(doc, out, size);
}

void onAck(char* topic, uint8_t* payload, unsigned int len) {
  char t[12];
  if (!storeSent || len >= sizeof(t)) return;
  memcpy(t, payload, len);
  t[len] = 0;
  const Reading& r = store[storeTail];
  // acks come in the order the readings were sent, so it can only be for the oldest
  if (ackEnv == topic ? !r.env : r.env) return;
  if (strtoul(t, nullptr, 10) != epochAt(r.ms)) return;
  lastAck = millis();
  storeDrop();
}

void forward() {
  if (!mqtt.connected()) {
    storeSent = 0;  // whatever wasn't confirmed goes again
    mqttSince = millis();
    return;
  }
  char buf[256];
  if (!baseEpoch) {
    uint32_t t = time(nullptr);
    if (t > 1700000000UL) {
      setClock(t);
    } else if (millis() - mqttSince > 30000 && storeLen) {
      // No clock anywhere (a broker without broker_beacon.py and no internet): send what is fresh
      // and let the backend stamp it. Older readings can't be placed in time.
      if (millis() - store[storeTail].ms < 10000) {
        size_t n = toJson(store[storeTail], false, buf, sizeof(buf));
        mqtt.publish((store[storeTail].env ? topicEnv : topicVitals).c_str(), (const uint8_t*)buf, n, false);
      } else {
        storeLost++;
      }
      storeDrop();
    }
    return;
  }
  if (!storeSent) lastAck = millis();
  if (millis() - lastAck > 10000) storeSent = 0;  // not stored (ingest still starting?): send again
  if (storeSent < storeLen && storeSent < IN_FLIGHT) {  // one per loop, so sampling goes on
    const Reading& r = store[(storeTail + storeSent) % STORE_N];
    size_t n = toJson(r, true, buf, sizeof(buf));
    if (mqtt.publish((r.env ? topicEnv : topicVitals).c_str(), (const uint8_t*)buf, n, false)) storeSent++;
  }
}

// USB serial copy (backup path via barn/serial_bridge.py)
void report(const Reading& r) {
  char buf[256];
  toJson(r, false, buf, sizeof(buf));
  Serial.println(buf);
  storeAdd(r);
}

void sendVitals() {
  Reading r = {};
  r.ms = millis();
  r.hr = hrOk ? hr : 0;
  r.spo2 = spo2Ok ? spo2 : 0;
  r.temp10 = isnan(bodyT) ? NO_TEMP : lroundf(bodyT * 10);
  lastActivity = act.n ? act.mean() : NAN;
  r.x = act.n ? min(lroundf(act.mean() * 10000), 65000L) : NO_X;
  r.steps = haveImu ? (int16_t)act.steps : -1;
  r.rssi = WiFi.status() == WL_CONNECTED ? WiFi.RSSI() : 0;
  stepsTotal += act.steps;
  act.reset();
  report(r);
  digitalWrite(PIN_LED, LOW);  // short blink
  delay(20);
  digitalWrite(PIN_LED, HIGH);
}

void sendEnv() {
  if (isnan(airT)) return;  // nothing valid to report
  Reading r = {};
  r.ms = millis();
  r.env = true;
  r.temp10 = lroundf(airT * 10);
  r.x = lroundf(airH * 10);
  report(r);
}

// ---------------------------------------------------------------- OLED
// `msg <text>` / `fill`: a big message or an all-white screen for 10 s, to test the display.
String oledMsg;
bool oledFill = false;
uint32_t oledMsgUntil = 0;

// Screen: "LMS Collar" title and a heartbeat sweep (like a patient monitor) always on; below
// them one reading at a time, switching every PAGE_MS. The sweep beats at the measured heart
// rate when there is one, else at a resting 72 bpm. The driver only sends the bytes that
// changed, and a sweep changes a few columns per frame, so animating barely loads the I2C
// bus the accelerometer and pulse sensor share.
// Layout (rows): title 3-14 (the yellow band of two-colour OLEDs), sweep 20-34, reading 44-58.
static const uint32_t FRAME_MS = 40, PAGE_MS = 2500;
static const uint8_t PAGES = 8, SWEEP_PX = 3, GAP_PX = 8, BASE_Y = 31, TEXT_Y = 41;
int8_t trace[128];   // y offset of the trace at each column
uint8_t cursorX = 0;
uint16_t beatPx = 0;  // pixels since the current beat started
uint8_t page = 0;
uint32_t lastPage = 0;

// one heartbeat (P wave, QRS spike, T wave), as y offsets per pixel; flat after it
int8_t beatShape(uint16_t d) {
  static const int8_t qrs[] = {2, -5, -11, -5, 3, 1};  // d = 12..17
  if (d >= 4 && d <= 9) return -lroundf(2 * sinf(PI * (d - 4) / 5));
  if (d >= 12 && d <= 17) return qrs[d - 12];
  if (d >= 22 && d <= 30) return -lroundf(3 * sinf(PI * (d - 22) / 8));
  return 0;
}

void advanceTrace() {
  // 75 px/s sweep: a beat every 4500/bpm px; at least 34 px so beats never overlap
  int bpm = hrOk ? hr : 72;
  uint16_t period = max(34, 4500 / max(bpm, 1));
  for (uint8_t i = 0; i < SWEEP_PX; i++) {
    cursorX = (cursorX + 1) % 128;
    if (++beatPx >= period) beatPx = 0;
    trace[cursorX] = beatShape(beatPx);
  }
}

bool inGap(uint8_t x) { return (uint8_t)((x - cursorX - 1) & 127) < GAP_PX; }  // just ahead of the cursor

String pageText(uint8_t p) {
  bool wifi = WiFi.status() == WL_CONNECTED;
  switch (p) {
    case 0:
    case 1: {
      const char* name = p == 0 ? "HR" : "SpO2";
      if (!havePpg) return String(name) + " no sensor";
      if (!ppgReady()) return String(name) + " wait...";
      if (p == 0) return hrOk ? "HR " + String(hr) + " bpm" : "HR no contact";
      return spo2Ok ? "SpO2 " + String(spo2) + "%" : "SpO2 --";
    }
    case 2:
      return isnan(airT) ? "Air --" : "Air " + String(airT, 1) + "°C";
    case 3:
      return isnan(airH) ? "Humidity --" : "Humidity " + String(airH, 0) + "%";
    case 4:
      return haveImu ? "Steps " + String(stepsTotal + act.steps) : "Steps --";
    case 5:
      if (cfg.ssid.isEmpty()) return "Wi-Fi not set";
      if (!wifi) return "Wi-Fi joining";
      return mqtt.connected() ? "Laptop online" : "Laptop offline";
    case 6:
      if (!haveThermo) return "Body: no probe";
      return isnan(bodyT) ? "Body: not on skin" : "Body " + String(bodyT, 1) + "°C";
    default:  // type this address into a phone's browser
      return wifi ? WiFi.localIP().toString() : "No Wi-Fi";
  }
}

void drawOled() {
  if (!haveOled || millis() - lastOled < FRAME_MS) return;
  lastOled = millis();
  if (!oledOn) return;
  oled->clear();
  oled->setTextAlignment(TEXT_ALIGN_CENTER);
  if (millis() < oledMsgUntil) {
    if (oledFill) {
      oled->fillRect(0, 0, 128, 64);
    } else {
      oled->setFont(ArialMT_Plain_24);
      oled->drawStringMaxWidth(64, 8, 128, oledMsg);
    }
    oled->display();
    return;
  }

  oled->setFont(ArialMT_Plain_16);
  oled->drawString(64, 0, "LMS Collar");

  advanceTrace();
  for (uint8_t x = 1; x < 128; x++)
    if (!inGap(x) && !inGap(x - 1)) oled->drawLine(x - 1, BASE_Y + trace[x - 1], x, BASE_Y + trace[x]);

  // the reading text changes at most twice a second, so most frames send only the sweep
  static String text;
  static uint32_t lastText = 0;
  if (millis() - lastPage >= PAGE_MS) {
    lastPage = millis();
    page = (page + 1) % PAGES;
    lastText = 0;
  }
  if (!lastText || millis() - lastText >= 500) {
    lastText = millis();
    text = pageText(page);
  }
  if (oled->getStringWidth(text) > 126) oled->setFont(ArialMT_Plain_10);  // long status lines
  oled->drawString(64, TEXT_Y, text);
  oled->display();
}

void pollButton() {
  static bool was = HIGH;
  static uint32_t t = 0;
  bool now = digitalRead(PIN_BUTTON);
  if (was == HIGH && now == LOW && millis() - t > 250) {
    t = millis();
    oledOn = !oledOn;
    if (haveOled) oledOn ? oled->displayOn() : oled->displayOff();
  }
  was = now;
}

// ---------------------------------------------------------------- serial commands
String line;

void printStatus() {
  Serial.printf("id=%s ssid=\"%s\" pass=%s mqtt=%s:%u user=%s\n", cfg.id.c_str(), cfg.ssid.c_str(),
                cfg.pass.isEmpty() ? "(none)" : "****", cfg.mqttHost.c_str(), cfg.mqttPort, cfg.mqttUser.c_str());
  Serial.printf("max30102=%s ir=%ld imu=%s oled=%s dht22=%s wifi=%s mqtt=%s\n", havePpg ? "yes" : "no", ppgRaw(),
                haveImu ? "yes" : "no", haveOled ? "yes" : "no",
                isnan(airT) ? "no reading" : "ok", WiFi.status() == WL_CONNECTED ? WiFi.localIP().toString().c_str() : "down",
                mqtt.connected() ? "up" : "down");
  Serial.printf("body_probe=%s waiting=%u lost=%u clock=%s\n", !haveThermo ? "no" : isnan(bodyT) ? "not on skin" : "ok",
                storeLen, (unsigned)storeLost, baseEpoch ? "set" : "not yet");
}

void run(String cmd) {
  cmd.trim();
  if (cmd.isEmpty()) return;
  int sp = cmd.indexOf(' ');
  String name = sp < 0 ? cmd : cmd.substring(0, sp);
  String arg = sp < 0 ? "" : cmd.substring(sp + 1);
  arg.trim();
  name.toLowerCase();
  bool changed = true;

  if (name == "help" || name == "?") {
    Serial.println(HELP);
    changed = false;
  } else if (name == "show") {
    printStatus();
    changed = false;
  } else if (name == "id" && arg.length()) {
    cfg.id = arg;
  } else if (name == "ssid") {
    cfg.ssid = arg;
  } else if (name == "pass") {
    cfg.pass = arg;
  } else if (name == "mqtt" && arg.length()) {
    int sp2 = arg.indexOf(' ');
    cfg.mqttHost = sp2 < 0 ? arg : arg.substring(0, sp2);
    uint16_t port = sp2 < 0 ? MQTT_PORT : arg.substring(sp2 + 1).toInt();
    cfg.mqttPort = port ? port : MQTT_PORT;
  } else if (name == "user" && arg.length()) {
    cfg.mqttUser = arg;
  } else if (name == "mqttpass") {
    cfg.mqttPass = arg;
  } else if (name == "scan") {
    i2cScan();
    changed = false;
  } else if (name == "scanall") {
    i2cScanAll();
    changed = false;
  } else if (name == "lines") {
    i2cLineTest();
    changed = false;
  } else if (name == "msg" || name == "fill") {
    oledMsg = arg;
    oledFill = name == "fill";
    oledMsgUntil = millis() + 10000;
    lastOled = 0;
    Serial.println(haveOled ? "ok: on the OLED for 10 s" : "no OLED found at boot (scan, then reboot)");
    changed = false;
  } else if (name == "raw") {
    rawMode = !rawMode;
    Serial.println(rawMode ? "raw on (type raw to stop)" : "raw off");
    changed = false;
  } else if (name == "factory") {
    LittleFS.remove(CFG_FILE);
    Serial.println("ok: saved settings cleared, defaults from lms_config after reboot");
    changed = false;
  } else if (name == "reboot") {
    Serial.println("rebooting");
    Serial.flush();
    ESP.restart();
  } else {
    Serial.printf("unknown or incomplete command: %s (type help)\n", cmd.c_str());
    changed = false;
  }
  if (changed) Serial.println(settingsSave() ? "ok: saved; type reboot to apply" : "error: could not save");
}

void pollSerial() {
  while (Serial.available()) {
    char c = Serial.read();
    if (c == '\n' || c == '\r') {
      if (line.length()) run(line);
      line = "";
    } else if (line.length() < 120) {
      line += c;
    }
  }
}

// ----------------------------------------------------------------
void setup() {
  Serial.begin(115200);
  delay(200);
  Serial.println();
  pinMode(PIN_LED, OUTPUT);
  digitalWrite(PIN_LED, HIGH);
  pinMode(PIN_BUTTON, INPUT_PULLUP);
  if (!LittleFS.begin()) Serial.println("LittleFS mount failed - settings won't be saved");
  settingsLoad();
  setupSensors();
  topicVitals = "lms/collar/" + cfg.id + "/vitals";
  topicEnv = "lms/barn/" + cfg.id + "-collar/env";
  ackVitals = "lms/ack/" + cfg.id;
  ackEnv = "lms/ack/" + cfg.id + "-collar";
  // an unreachable laptop would otherwise stall the loop ~5 s per try, dropping pulse samples
  net.setTimeout(1500);
  mqtt.setSocketTimeout(2);
  mqtt.setCallback(onAck);
  mqtt.setKeepAlive(5);  // notice a vanished laptop sooner than the default 15 s
  configTime(0, 0, "pool.ntp.org");  // used only until the laptop tells the time
  if (cfg.ssid.isEmpty()) Serial.println("no Wi-Fi set: readings go to USB serial only (type help)");
  else startWifi();
  setupWeb();
  lastReport = lastEnv = millis();
  Serial.println("ready (type help for commands)");
}

void loop() {
  pollSerial();
  sampleSensors();
  maintainNet();
  forward();
  pollButton();
  drawOled();
  if (millis() - lastReport >= REPORT_SECONDS * 1000UL) {
    lastReport = millis();
    sendVitals();
  }
  if (millis() - lastEnv >= ENV_SECONDS * 1000UL) {
    lastEnv = millis();
    sendEnv();
  }
  delay(2);
}
