// LMS cattle collar firmware for ESP8266 (ESPresso Lite V2 / ESP-WROOM-02, NodeMCU).
//
// Every REPORT_SECONDS one JSON reading matching common/schemas.py VitalsMsg goes to
// lms/collar/<id>/vitals:
//   {"animal_id":"C001","hr":72,"spo2":98,"body_temp":null,"activity":0.041,"steps":3,"battery":null,"rssi":-61}
// Every ENV_SECONDS the DHT22 air reading goes to lms/barn/<id>-collar/env as an EnvMsg, so the
// dashboard's Herd page shows the air right at the animal (heat stress / THI).
// A sensor that is missing or has no valid reading sends null - never a made-up value.
// hr/spo2 come from a MAX30102 (src/ppg.cpp, 4 s window) and are sent only when steady (updatePulse).
// body_temp comes from an optional DS18B20 probe against the skin; the DHT22 only measures the air.
//
// Readings wait in memory (about an hour) while the laptop can't be reached, each with the time it
// was taken, and are dropped only once the backend confirms them (see "store and forward").
//
// Every reading is also printed as a JSON line on USB serial.
//
// On Wi-Fi the collar also serves its own page at http://<its ip>/ (the display shows the address; also
// http://belt-c001.local), so any phone or laptop on that network sees live readings without the
// backend. The laptop's address is found by itself from infra/broker_beacon.py.
//
// Sensors: GY-521 (any MPU6050-family chip, via LmsImu), and the MAX30102 share I2C;
// DHT22 on its own pin. Everything is optional and detected at boot (`scan` lists I2C).
// The display (1.8" ST7735 TFT, src/screen.cpp) is on SPI and can't be detected.

#include <Arduino.h>
#include <ArduinoJson.h>
#include <algorithm>
#include <DHT.h>
#include <DallasTemperature.h>
#include <ESP8266HTTPClient.h>
#include <ESP8266WebServer.h>
#include <ESP8266WiFi.h>
#include <ESP8266mDNS.h>
#include <LittleFS.h>
#include <LmsImu.h>
#include <OneWire.h>
#include <PubSubClient.h>
#include <WiFiUdp.h>
#include <Wire.h>
#include <bearssl/bearssl_hmac.h>

#include "ppg.h"
#include "screen.h"
#include "web_page.h"

#if __has_include("lms_config.h")
#include "lms_config.h"
#else
#include "lms_config.example.h"
#warning "Using lms_config.example.h defaults - set Wi-Fi/MQTT over serial (type help) or create lms_config.h"
#endif

#ifndef PIN_TFT_CS
#error "lms_config.h is older than the TFT display: copy the pins from lms_config.example.h (the body probe moved too)"
#endif

// ---------------------------------------------------------------- settings (LittleFS)
struct Settings {
  String id, ssid, pass, mqttHost, mqttUser, mqttPass;
  uint16_t mqttPort;
  uint8_t tab = TAB_BLACK;  // display type and which way up, see the `tft` command
  bool flip = false;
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
    "  dht                      does the DHT22 answer, and on which pin?\n"
    "  msg Hello | colors       big text / named colour bars for 10 s (display test)\n"
    "  tft black|red|green [flip]  display type: try another if colours are swapped or an edge is noisy\n"
    "  raw                      stream pulse IR + acceleration + DHT22 (again to stop)\n"
    "  pulse                    stream every pulse sample as P,infrared,red (again to stop)\n"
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
    else if (k == "tab") cfg.tab = v.toInt();
    else if (k == "flip") cfg.flip = v.toInt();
  }
  f.close();
}

bool settingsSave() {
  File f = LittleFS.open(CFG_FILE, "w");
  if (!f) return false;
  f.printf("id=%s\nssid=%s\npass=%s\nmhost=%s\nmport=%u\nmuser=%s\nmpass=%s\ntab=%u\nflip=%u\n", cfg.id.c_str(), cfg.ssid.c_str(),
           cfg.pass.c_str(), cfg.mqttHost.c_str(), cfg.mqttPort, cfg.mqttUser.c_str(), cfg.mqttPass.c_str(),
           cfg.tab, cfg.flip);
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
bool haveImu = false, havePpg = false, rawMode = false;
float lastG = 0, airT = NAN, airH = NAN;
int32_t hr = 0, spo2 = 0;
bool hrOk = false, spo2Ok = false;
float lastActivity = NAN;  // mean movement of the last report, for the web page
uint32_t lastImu = 0, lastRaw = 0, lastDht = 0, lastDhtOk = 0, lastReport = 0, lastEnv = 0;
uint32_t stepsTotal = 0;  // since boot, for the display (act.steps restarts every report)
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
  // not 0/2/15 (boot-mode pins: driving them hung the scan) nor 1/3 (USB serial), nor 13/14 (the display)
  const uint8_t pins[] = {4, 5, 12};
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

// `dht`: ask for a reading by hand on the DHT22's pin and the free pins next to it. A working sensor
// pulls the line low within 200 us and then sends 40 bits (over 80 level changes).
void dhtPinTest() {
  static const struct {
    uint8_t pin;
    const char* label;
  } pins[] = {{PIN_DHT, "its own pin"}, {0, "D3"}, {2, "D4"}};
  for (auto& p : pins) {
    pinMode(p.pin, INPUT_PULLUP);
    delay(2);
    bool idleHigh = digitalRead(p.pin);
    pinMode(p.pin, OUTPUT);
    digitalWrite(p.pin, LOW);
    delay(2);
    pinMode(p.pin, INPUT_PULLUP);
    delayMicroseconds(5);  // time for the pull-up to raise the line
    uint16_t edges = 0;
    noInterrupts();
    bool level = digitalRead(p.pin);
    for (uint32_t t0 = micros(); micros() - t0 < 6000;) {
      bool now = digitalRead(p.pin);
      if (now != level) edges++;
      level = now;
    }
    interrupts();
    Serial.printf("  GPIO%u (%s): %s, %u level changes -> %s\n", p.pin, p.label, idleHigh ? "idle HIGH" : "held LOW", edges,
                  edges > 60   ? "DHT22 answers here"
                  : edges > 3  ? "something answers, but badly: loose wire?"
                  : !idleHigh  ? "line pulled to GND: sensor without power, or wired backwards"
                               : "nothing connected, or the sensor has no power");
  }
  pinMode(PIN_LED, OUTPUT);
  digitalWrite(PIN_LED, HIGH);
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

// Twice a second run the pulse algorithm on the last 4 s. It returns wild numbers while the sensor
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
  if (millis() - last < 500) return;
  last = millis();
  int32_t h, o;
  bool hOk, oOk;
  ppgResult(h, hOk, o, oOk);
  if (ppgRaw() <= PPG_CONTACT) hrS = spS = Steady();  // lifted off: don't keep showing the old values
  if (!havePpg || ppgRaw() <= PPG_CONTACT) {  // lifted off: the old values go at once
    hrS = spS = Steady();
    hrOk = spo2Ok = false;
    return;
  }
  hrS.add(hOk, h);
  spS.add(oOk, o);
  // A small movement spoils a few seconds. Keep the last steady value that long while the skin stays on.
  static uint32_t hrAt = 0, spAt = 0;
  if (hrS.get(15, hr)) {
    hrOk = true;
    hrAt = last;
  } else if (last - hrAt > 6000) {
    hrOk = false;
  }
  if (spS.get(4, spo2)) {
    spo2Ok = true;
    spAt = last;
  } else if (last - spAt > 6000) {
    spo2Ok = false;
  }
  spo2Ok = spo2Ok && hrOk;  // never an SpO2 without a pulse
}

void setupSensors() {
  Wire.begin(PIN_SDA, PIN_SCL);
  Wire.setClock(100000);  // 100 kHz: long jumper wires + several devices; faster gave ghost addresses
  checkSensors();
  dht.begin();
  Serial.printf("collar %s  max30102:%s  imu:%s", cfg.id.c_str(), havePpg ? "yes" : "no", haveImu ? "yes" : "no");
  if (haveImu) Serial.printf(" (0x%02X id 0x%02X)", imu.addr, imu.whoami);
  Serial.println("  dht22: first read in 2 s");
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
    lastMqttTry = millis() - 60000;  // try it now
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
  doc["contact"] = havePpg && ppgRaw() > PPG_CONTACT;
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
  // without its beacon only try once a minute. With it every second, slower if that keeps failing
  // (wrong password, port blocked).
  bool heard = lastBeacon && millis() - lastBeacon < BEACON_SILENT_MS;
  uint32_t wait = !heard ? 60000 : mqttFails < 10 ? 1000 : 5000;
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

// USB serial copy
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

// ---------------------------------------------------------------- weather
// While the DHT22 gives no reading, the display shows the town's weather instead, as TEMP rather
// than AIR. It is fetched every hour and only displayed: it is not a measurement at the animal, so it is
// never sent as one.
float weatherT = NAN, weatherH = NAN;

void pollWeather() {
  static uint32_t last = 0, wait = 0;
  if (!isnan(airT) || WiFi.status() != WL_CONNECTED || millis() < 8000 || millis() - last < wait) return;
  WiFiClient client;
  HTTPClient http;
  http.setTimeout(3000);
  int code = 0;
  if (http.begin(client, "http://api.open-meteo.com/v1/forecast?" WEATHER_AT "&current=temperature_2m,relative_humidity_2m"))
    code = http.GET();
  bool ok = false;
  if (code == 200) {
    JsonDocument doc;
    if (!deserializeJson(doc, http.getString())) {
      JsonVariant t = doc["current"]["temperature_2m"], h = doc["current"]["relative_humidity_2m"];
      if ((ok = t.is<float>() && h.is<float>())) {
        weatherT = t;
        weatherH = h;
      }
    }
  }
  http.end();
  last = millis();
  wait = ok ? 3600000UL : isnan(weatherT) ? 15000UL : 60000UL;
  if (ok) Serial.printf("weather: " WEATHER_NAME " %.1f C, %.0f %%\n", weatherT, weatherH);
  else Serial.printf("weather: no answer (%d), trying again in %u s\n", code, (unsigned)(wait / 1000));
}

// ---------------------------------------------------------------- display
void drawScreen() {
  static uint32_t last = 0;
  if (!last || millis() - last >= 500) {
    last = millis();
    screenSet(TILE_TITLE, "LMS " + cfg.id, C_WHITE);
    const char* why = !havePpg ? "no sensor" : ppgRaw() <= PPG_CONTACT ? "no contact" : "measuring";
    screenSet(TILE_HR, hrOk ? String(hr) : String(why), hrOk ? C_RED : C_GREY);
    screenSet(TILE_SPO2, spo2Ok ? String(spo2) : String(why), spo2Ok ? C_BLUE : C_GREY);
    if (!haveThermo) screenSet(TILE_BODY, "no probe", C_GREY);
    else if (isnan(bodyT)) screenSet(TILE_BODY, "off skin", C_GREY);
    else screenSet(TILE_BODY, String(bodyT, 1), C_WHITE);
    bool town = isnan(airT) && !isnan(weatherT);
    float t = town ? weatherT : airT, h = town ? weatherH : airH;
    screenSet(TILE_AIR, isnan(t) ? String("--") : String(t, 1), isnan(t) ? C_GREY : C_WHITE,
              town ? "TEMP \xF8" "C" : "AIR \xF8" "C");  // TEMP = weather, AIR = the DHT22
    screenSet(TILE_HUMIDITY, isnan(h) ? String("--") : String(h, 0), isnan(h) ? C_GREY : C_WHITE);
    screenSet(TILE_STEPS, haveImu ? String(stepsTotal + act.steps) : String("--"), haveImu ? C_WHITE : C_GREY);
    // the address opens the belt's page in a phone's browser
    if (cfg.ssid.isEmpty()) screenSet(TILE_STATUS, "Wi-Fi not set", C_RED);
    else if (WiFi.status() != WL_CONNECTED) screenSet(TILE_STATUS, "Wi-Fi joining", C_RED);
    else if (mqtt.connected()) screenSet(TILE_STATUS, WiFi.localIP().toString(), C_GREEN);
    else screenSet(TILE_STATUS, WiFi.localIP().toString() + " no PC", C_AMBER);
  }
  screenLoop(hrOk ? hr : 72);  // a resting 72 bpm while there is no reading
}

// ---------------------------------------------------------------- serial commands
String line;

// The slowest step of the loop since the last `show`. The pulse sensor holds 1.3 s of samples, so
// anything that blocks longer loses some.
const char* slowName = "-";
uint32_t slowMs = 0;
template <typename F>
void timed(const char* name, F step) {
  uint32_t t0 = millis();
  step();
  uint32_t t = millis() - t0;
  if (t > slowMs) {
    slowMs = t;
    slowName = name;
  }
}

void printStatus() {
  Serial.printf("id=%s ssid=\"%s\" pass=%s mqtt=%s:%u user=%s\n", cfg.id.c_str(), cfg.ssid.c_str(),
                cfg.pass.isEmpty() ? "(none)" : "****", cfg.mqttHost.c_str(), cfg.mqttPort, cfg.mqttUser.c_str());
  Serial.printf("max30102=%s ir=%ld imu=%s dht22=%s wifi=%s mqtt=%s\n", havePpg ? "yes" : "no", ppgRaw(),
                haveImu ? "yes" : "no", isnan(airT) ? "no reading" : "ok", WiFi.status() == WL_CONNECTED ? WiFi.localIP().toString().c_str() : "down",
                mqtt.connected() ? "up" : "down");
  ppgPrint();
  Serial.printf("up=%us heap=%u block=%u stack=%u slowest=%s %u ms\n", (unsigned)(millis() / 1000), ESP.getFreeHeap(),
                ESP.getMaxFreeBlockSize(), ESP.getFreeContStack(), slowName, (unsigned)slowMs);
  slowMs = 0;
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
  } else if (name == "dht") {
    dhtPinTest();
    changed = false;
  } else if (name == "msg") {
    screenMessage(arg);
    changed = false;
  } else if (name == "colors") {
    screenTest();
    changed = false;
  } else if (name == "tft" && (arg.startsWith("black") || arg.startsWith("red") || arg.startsWith("green"))) {
    cfg.tab = arg.startsWith("black") ? TAB_BLACK : arg.startsWith("red") ? TAB_RED : TAB_GREEN;
    cfg.flip = arg.endsWith("flip");
  } else if (name == "raw") {
    rawMode = !rawMode;
    Serial.println(rawMode ? "raw on (type raw to stop)" : "raw off");
    changed = false;
  } else if (name == "pulse") {
    ppgStream = !ppgStream;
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
  if (!LittleFS.begin()) Serial.println("LittleFS mount failed - settings won't be saved");
  settingsLoad();
  // before the sensors: starting SPI also claims GPIO12, which dht.begin() then takes back for the DHT22
  screenBegin(PIN_TFT_CS, PIN_TFT_DC, PIN_TFT_RST, cfg.tab, cfg.flip);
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
  timed("sensors", sampleSensors);
  timed("network", maintainNet);
  timed("forward", forward);
  timed("weather", pollWeather);
  timed("screen", drawScreen);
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
