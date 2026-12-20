// The smart belt: reads the sensors, shows them on its display and sends them to the laptop.
// Board: NodeMCU (ESP8266 chip). Wiring: see GUIDE.md.
//
// Arduino programs have two functions: setup() runs once at power-on, loop() runs again and again
// for ever. Both are at the bottom. Nothing in loop() may take long, because the pulse sensor must be
// read all the time.
//
// Every 5 seconds one Reading goes into a waiting line. When the laptop answers "saved" it leaves the
// line. If the laptop is off, up to an hour of readings waits and goes out later.
//
// A sensor without a reading sends nothing. The belt never makes a value up.

#include <Arduino.h>
#include <ArduinoJson.h>
#include <DHT.h>
#include <DallasTemperature.h>
#include <ESP8266HTTPClient.h>
#include <ESP8266WebServer.h>
#include <ESP8266WiFi.h>
#include <LittleFS.h>
#include <OneWire.h>
#include <Wire.h>

#include "motion.h"
#include "pulse.h"
#include "screen.h"
#include "web_page.h"

// Pins. The name printed on the board is behind each number.
const int PIN_SDA = 4, PIN_SCL = 5;       // D2, D1: pulse sensor and accelerometer share these two wires
const int PIN_AIR = 12;                   // D6: DHT22, air temperature and humidity
const int PIN_BODY = 0;                   // D3: DS18B20, body temperature
const int PIN_SCREEN_CS = 15, PIN_SCREEN_DC = 16;  // D8, D0 (the display also uses D5 and D7)

Pulse pulse;
Motion motion;
DHT airSensor(PIN_AIR, DHT22);
OneWire bodyWire(PIN_BODY);
DallasTemperature bodySensor(&bodyWire);
Screen screen;

float bodyTemp = NAN, airTemp = NAN, humidity = NAN;  // NAN ("not a number") = no reading
float townTemp = NAN, townHumidity = NAN;             // the town's weather, only for the display
float movement = NAN;                                 // average of the last 5 seconds

// ---------------------------------------------------------------- settings
// Typed over USB once (see "help") and kept in the belt's flash memory, so no password is in this code.
struct {
  String id = "C001", ssid, pass, server, key, display = "black", flip = "0";
} settings;

const char* HELP =
    "Type a setting and its value, for example:\n"
    "  id C001                          name of the animal\n"
    "  ssid MyHotspot                   Wi-Fi name (2.4 GHz)\n"
    "  pass secret                      Wi-Fi password\n"
    "  server http://192.168.137.1:8000 the laptop\n"
    "  key ...                          DEVICE_KEY from the laptop's .env\n"
    "  display black|red|green          display type, if its colours or edges look wrong\n"
    "  flip 0|1                         1 = display upside down\n"
    "or a command:\n"
    "  show     settings and sensors\n"
    "  reboot   start again with the new settings";

String* findSetting(const String& name) {
  if (name == "id") return &settings.id;
  if (name == "ssid") return &settings.ssid;
  if (name == "pass") return &settings.pass;
  if (name == "server") return &settings.server;
  if (name == "key") return &settings.key;
  if (name == "display" || name == "tab") return &settings.display;  // "tab" is its old name
  if (name == "flip") return &settings.flip;
  return nullptr;
}

const char* SETTING_NAMES[] = {"id", "ssid", "pass", "server", "key", "display", "flip"};

void loadSettings() {  // the file has one "name=value" on each line
  File file = LittleFS.open("/lms.cfg", "r");
  while (file && file.available()) {
    String line = file.readStringUntil('\n');
    int equals = line.indexOf('=');
    String* setting = findSetting(line.substring(0, equals));
    if (equals > 0 && setting) *setting = line.substring(equals + 1);
  }
}

void saveSettings() {
  File file = LittleFS.open("/lms.cfg", "w");
  for (const char* name : SETTING_NAMES) file.print(String(name) + "=" + *findSetting(name) + "\n");
  file.close();
}

// ---------------------------------------------------------------- sensors
// Temperatures change slowly, so every 2.5 seconds is enough.
void readTemperatures() {
  static uint32_t last = 0, airOkAt = 0;
  if (millis() - last < 2500) return;
  last = millis();

  float t = airSensor.readTemperature(), h = airSensor.readHumidity();
  if (!isnan(t) && !isnan(h)) {
    airTemp = t;
    humidity = h;
    airOkAt = millis();
  } else if (millis() - airOkAt > 8000) {  // one missed reading is normal, three are not
    airTemp = humidity = NAN;
  }

  // The body probe needs 0.75 s to measure. We take the result we asked for last time and ask again.
  float body = bodySensor.getTempCByIndex(0);
  bodyTemp = body > 25 && body < 45 ? body : NAN;  // outside that it isn't lying against an animal
  if (body == DEVICE_DISCONNECTED_C) {
    bodySensor.begin();  // look for a probe that was plugged in just now
    bodySensor.setWaitForConversion(false);
  }
  bodySensor.requestTemperatures();
}

// ---------------------------------------------------------------- the waiting line
struct Reading {
  uint32_t takenAt;  // millis() = milliseconds since power-on
  float bodyTemp, movement, airTemp, humidity;
  uint16_t steps;
  uint8_t heartRate, oxygen;  // 0 = no reading
};
const int LINE_SIZE = 720;  // 1 hour at one every 5 seconds
Reading line[LINE_SIZE];    // used as a ring: after the last place comes the first again
int lineStart = 0, lineLength = 0;
bool laptopAnswers = false;

void takeReading() {
  static uint32_t last = 0, stepsBefore = 0;
  if (millis() - last < 5000) return;
  last = millis();
  movement = motion.average();
  if (lineLength == LINE_SIZE) {  // full: the oldest one goes
    lineStart = (lineStart + 1) % LINE_SIZE;
    lineLength--;
  }
  line[(lineStart + lineLength) % LINE_SIZE] = {
      millis(), bodyTemp, movement, airTemp, humidity, (uint16_t)(motion.steps - stepsBefore),
      (uint8_t)pulse.heartRate, (uint8_t)pulse.oxygen};
  lineLength++;
  stepsBefore = motion.steps;
}

void put(JsonObject json, const char* name, float value, int digits) {
  if (!isnan(value)) json[name] = serialized(String(value, digits));
}

void sendReadings() {
  static uint32_t last = 0;
  // Asking a laptop that isn't there costs a second in which pulse samples get lost. So then ask rarely.
  uint32_t pause = !laptopAnswers ? 60000 : lineLength > 5 ? 500 : 5000;
  if (last && millis() - last < pause) return;
  if (!lineLength || WiFi.status() != WL_CONNECTED || settings.server.isEmpty()) return;

  JsonDocument message;
  message["id"] = settings.id;
  JsonArray readings = message["readings"].to<JsonArray>();
  int count = min(lineLength, 8);
  for (int i = 0; i < count; i++) {
    const Reading& r = line[(lineStart + i) % LINE_SIZE];
    JsonObject json = readings.add<JsonObject>();
    json["age_s"] = (millis() - r.takenAt) / 1000;  // the belt has no clock, the laptop has
    if (r.heartRate) json["heart_rate"] = r.heartRate;
    if (r.oxygen) json["oxygen"] = r.oxygen;
    if (!isnan(r.movement)) json["steps"] = r.steps;
    put(json, "movement", r.movement, 4);
    put(json, "body_temp", r.bodyTemp, 1);
    put(json, "air_temp", r.airTemp, 1);
    put(json, "humidity", r.humidity, 0);
  }
  String text;
  serializeJson(message, text);

  WiFiClient client;
  HTTPClient http;
  client.setTimeout(1000);
  http.setTimeout(1000);
  int answer = -1;
  if (http.begin(client, settings.server + "/api/belt")) {
    http.addHeader("Content-Type", "application/json");
    http.addHeader("X-LMS-Key", settings.key);
    answer = http.POST(text);
    http.end();
  }
  last = millis();
  laptopAnswers = answer == 200;
  if (laptopAnswers) {
    lineStart = (lineStart + count) % LINE_SIZE;
    lineLength -= count;
  } else {
    Serial.printf("laptop did not save (%d%s), %d readings waiting\n", answer,
                  answer == 401 ? " wrong key" : answer < 0 ? " not reached" : "", lineLength);
  }
}

// ---------------------------------------------------------------- the belt's own web page
ESP8266WebServer web(80);

void sendData() {
  JsonDocument json;
  JsonObject data = json.to<JsonObject>();
  data["id"] = settings.id;
  data["laptop"] = laptopAnswers;
  data["waiting"] = lineLength;
  if (pulse.heartRate) data["heart_rate"] = pulse.heartRate;
  if (pulse.oxygen) data["oxygen"] = pulse.oxygen;
  if (motion.connected) data["steps"] = motion.steps;
  put(data, "movement", movement, 3);
  put(data, "body_temp", bodyTemp, 1);
  put(data, "air_temp", airTemp, 1);
  put(data, "humidity", humidity, 0);
  String text;
  serializeJson(json, text);
  web.send(200, "application/json", text);
}

// While the air sensor gives nothing, the display shows the town's weather from the internet instead,
// called TEMP and not AIR. It is not measured at the animal, so it is never sent as a reading.
void fetchWeather() {
  static uint32_t last = 0, pause = 8000;
  if (!isnan(airTemp) || WiFi.status() != WL_CONNECTED || millis() - last < pause) return;
  WiFiClient client;
  HTTPClient http;
  http.setTimeout(3000);
  http.begin(client, "http://api.open-meteo.com/v1/forecast?latitude=21.15&longitude=79.09"  // Nagpur
                     "&current=temperature_2m,relative_humidity_2m");
  bool worked = http.GET() == 200;
  if (worked) {
    JsonDocument answer;
    worked = !deserializeJson(answer, http.getString());
    townTemp = answer["current"]["temperature_2m"] | NAN;
    townHumidity = answer["current"]["relative_humidity_2m"] | NAN;
  }
  http.end();
  last = millis();
  pause = worked ? 3600000 : 60000;  // every hour, or try again in a minute
}

// ---------------------------------------------------------------- display
void show(TileName tile, const char* label, bool ok, const String& value, uint16_t color, const char* otherwise = "--") {
  screen.set(tile, ok ? value : String(otherwise), ok ? color : GREY, label);
}

void updateScreen() {
  static uint32_t last = 0;
  if (millis() - last > 500) {
    last = millis();
    const char* why = !pulse.connected ? "no sensor" : !pulse.touched() ? "no contact" : "measuring";
    bool town = isnan(airTemp);
    float t = town ? townTemp : airTemp, h = town ? townHumidity : humidity;
    screen.set(TITLE, "LMS " + settings.id, WHITE);
    show(HEART, "HEART bpm", pulse.heartRate, String(pulse.heartRate), RED, why);
    show(OXYGEN, "SpO2 %", pulse.oxygen, String(pulse.oxygen), BLUE, why);
    show(BODY, "BODY \xF8" "C", !isnan(bodyTemp), String(bodyTemp, 1), WHITE, "no probe");
    show(AIR, town ? "TEMP \xF8" "C" : "AIR \xF8" "C", !isnan(t), String(t, 1), WHITE);
    show(HUMIDITY, "HUMIDITY %", !isnan(h), String(h, 0), WHITE);
    show(STEPS, "STEPS", motion.connected, String(motion.steps), WHITE);
    if (settings.ssid.isEmpty()) screen.set(BOTTOM, "Wi-Fi not set", RED);
    else if (WiFi.status() != WL_CONNECTED) screen.set(BOTTOM, "Wi-Fi joining", RED);
    else if (laptopAnswers) screen.set(BOTTOM, WiFi.localIP().toString(), GREEN);
    else screen.set(BOTTOM, WiFi.localIP().toString() + " no PC", AMBER);
  }
  screen.update(pulse.heartRate ? pulse.heartRate : 72);  // without a reading the line just moves calmly
}

// ---------------------------------------------------------------- commands over USB
void printStatus() {
  Serial.printf("id=%s ssid=%s server=%s key=%s\n", settings.id.c_str(), settings.ssid.c_str(), settings.server.c_str(),
                settings.key.isEmpty() ? "(none)" : "****");
  Serial.printf("pulse sensor: %s, heart %d, oxygen %d\n", pulse.connected ? "found" : "NOT FOUND", pulse.heartRate, pulse.oxygen);
  Serial.printf("accelerometer: %s, %u steps\n", motion.connected ? "found" : "NOT FOUND", (unsigned)motion.steps);
  Serial.printf("body probe: %.1f   air: %.1f C %.0f %%   (nan = no reading)\n", bodyTemp, airTemp, humidity);
  Serial.printf("wifi: %s   laptop: %s   waiting: %d   free memory: %u\n",
                WiFi.status() == WL_CONNECTED ? WiFi.localIP().toString().c_str() : "not connected",
                laptopAnswers ? "answers" : "no answer", lineLength, (unsigned)ESP.getFreeHeap());
}

void runCommand(String text) {
  text.trim();
  int space = text.indexOf(' ');
  String name = space < 0 ? text : text.substring(0, space);
  String value = space < 0 ? "" : text.substring(space + 1);
  String* setting = findSetting(name);
  if (name == "show") {
    printStatus();
  } else if (name == "reboot") {
    ESP.restart();
  } else if (setting && space > 0) {
    *setting = value;
    saveSettings();
    Serial.println("saved. Type reboot to use it");
  } else if (name.length()) {
    Serial.println(HELP);
  }
}

void readCommands() {
  static String text;
  while (Serial.available()) {
    char letter = Serial.read();
    if (letter == '\n' || letter == '\r') {
      runCommand(text);
      text = "";
    } else if (text.length() < 200) {
      text += letter;
    }
  }
}

// ---------------------------------------------------------------- start
void setup() {
  Serial.begin(115200);
  Serial.println("\nLMS belt. Type help");
  LittleFS.begin();
  loadSettings();
  screen.begin(PIN_SCREEN_CS, PIN_SCREEN_DC, settings.display, settings.flip == "1");  // before the DHT22: it shares D6 for a moment
  Wire.begin(PIN_SDA, PIN_SCL);
  airSensor.begin();
  bodySensor.begin();
  bodySensor.setWaitForConversion(false);

  WiFi.persistent(false);
  WiFi.mode(WIFI_STA);
  WiFi.setSleepMode(WIFI_NONE_SLEEP);  // answers the web page at once
  WiFi.setAutoReconnect(true);         // comes back by itself when the hotspot was off
  if (settings.ssid.length()) WiFi.begin(settings.ssid, settings.pass);

  web.on("/", []() { web.send_P(200, "text/html", WEB_PAGE); });
  web.on("/data", sendData);
  web.begin();
}

void loop() {
  pulse.update();
  motion.update();
  readTemperatures();
  takeReading();
  sendReadings();
  fetchWeather();
  updateScreen();
  web.handleClient();
  readCommands();
  delay(2);
}
