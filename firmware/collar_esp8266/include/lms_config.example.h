// Defaults for a freshly flashed ESP8266 collar. Copy to lms_config.h (gitignored) to change
// them, or set id / ssid / pass / mqtt / user / mqttpass over USB serial (type `help`); those
// are saved in flash (LittleFS) and survive reboots and re-flashing of the same layout.
#pragma once

#define ANIMAL_ID      "C001"
#define WIFI_SSID      ""          // empty = no Wi-Fi until set with `ssid ...` and `pass ...`
#define WIFI_PASSWORD  ""
// The laptop/Pi running Mosquitto (see infra/). Same user/password as MQTT_* in the repo .env.
#define MQTT_HOST      "192.168.137.1"
#define MQTT_PORT      1883
#define MQTT_USER      "lms"
#define MQTT_PASSWORD  "change-me"

// --- timing ---
#define REPORT_SECONDS 5    // vitals (activity/steps) to lms/collar/<id>/vitals
#define ENV_SECONDS    30   // DHT22 air reading to lms/barn/<id>-collar/env

// --- shown on the display while there is no DHT22: the town's weather from open-meteo.com ---
#define WEATHER_NAME "TOWN"   // only for the serial log
#define WEATHER_AT   "latitude=21.15&longitude=79.09"

// --- pins: GPIO numbers (ESPresso Lite V2 labels; NodeMCU labels in brackets) ---
#define PIN_SDA     4    // [D2] top header "SDA": MAX30102 + GY-521 share I2C
#define PIN_SCL     5    // [D1] top header "SCL"
#define PIN_DHT     12   // [D6] header "3V3 12 14 GND": DHT22 data on 12 (10k pull-up to 3V3)
#define PIN_ONEWIRE 0    // [D3] DS18B20 body temperature probe (optional): data, 4.7k pull-up to 3V3
// 1.8" TFT: its SCK goes to GPIO14 [D5] and SDA to GPIO13 [D7] (the chip's SPI pins, fixed).
// ESPresso Lite: the on-board GPIO13 button shorts the display's data while pressed; leave it alone.
#define PIN_TFT_CS  15   // [D8] CS; -1 = CS wired to GND instead
#define PIN_TFT_DC  16   // [D0] A0 / DC
#define PIN_TFT_RST -1   // RESET goes to the board's own RST pin, so it needs no GPIO
#define PIN_LED     2    // [D4] on-board GPIO2 LED (active low): blinks on each send
