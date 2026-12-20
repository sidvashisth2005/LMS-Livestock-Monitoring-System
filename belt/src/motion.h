// Movement and steps from the GY-521 board (an MPU6050 accelerometer).
//
// It measures acceleration in g. Lying still it reads 1.0, because gravity always pulls.
// So movement = how far the reading is away from 1.0.
//
// We talk to the chip's registers ourselves: many cheap boards carry a sister chip that the usual
// libraries refuse, although it works exactly the same.
#pragma once
#include <Arduino.h>
#include <Wire.h>

struct Motion {
  bool connected = false;
  uint32_t steps = 0;  // since power-on

  // Call often. Reads the chip 50 times a second.
  void update() {
    if (millis() - lastRead < 20) return;
    lastRead = millis();
    float g = read();
    if (g < 0.2) {  // no answer, or the chip fell asleep after a loose wire: wake it every second
      connected = false;
      if (millis() - lastWake > 1000) wake();
      return;
    }
    connected = true;
    sum += fabs(g - 1);
    count++;
    // A step is a push above 1.25 g, then back under 1.05 g, at most one every 0.35 s.
    if (!pushing && g > 1.25 && millis() - lastStep > 350) {
      pushing = true;
      steps++;
      lastStep = millis();
    } else if (g < 1.05) {
      pushing = false;
    }
  }

  // Average movement since the last time this was asked; NAN = no readings.
  float average() {
    float result = count ? sum / count : NAN;
    sum = 0;
    count = 0;
    return result;
  }

 private:
  static const uint8_t ADDRESS = 0x68;
  uint32_t lastRead = 0, lastWake = 0, lastStep = 0, count = 0;
  float sum = 0;
  bool pushing = false;

  void write(uint8_t reg, uint8_t value) {
    Wire.beginTransmission(ADDRESS);
    Wire.write(reg);
    Wire.write(value);
    Wire.endTransmission();
  }

  void wake() {
    lastWake = millis();
    write(0x6B, 0);  // power on
    write(0x1C, 0);  // measure up to 2 g
  }

  // Length of the acceleration arrow (x, y, z) in g; 0 if the chip does not answer.
  float read() {
    Wire.beginTransmission(ADDRESS);
    Wire.write(0x3B);  // the six acceleration bytes start here
    if (Wire.endTransmission(false) != 0 || Wire.requestFrom(ADDRESS, (uint8_t)6) != 6) return 0;
    float squares = 0;
    for (int axis = 0; axis < 3; axis++) {
      int16_t value = Wire.read() << 8;
      value |= Wire.read();
      squares += (float)value * value;
    }
    return sqrt(squares) / 16384;  // 16384 = 1 g
  }
};
