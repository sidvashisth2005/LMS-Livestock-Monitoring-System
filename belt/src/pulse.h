// Heart rate and blood oxygen (SpO2) from the MAX30102 sensor.
//
// The sensor shines infrared and red light into the skin and measures how much comes back. With every
// heartbeat more blood flows in and a little less light returns. So the signal goes up and down once
// per beat, but only by about 0.1 to 2 %, on top of a big slow drift from tiny finger movements.
//
//   1. collect 4 seconds of light values (100 samples)
//   2. clean():   take the slow drift away, so only the beat is left
//   3. repeats(): compare the signal with itself shifted by some time. Where it fits best, that
//                 shift is the time between two beats ("autocorrelation")
//   4. oxygen:    blood with oxygen lets red light through differently, so the size of the red beat
//                 compared with the infrared beat gives SpO2
//
// If the beats don't repeat clearly there is NO number. We never show a guess.
#pragma once
#include <Arduino.h>
#include <MAX30105.h>
#include <Wire.h>

#include <algorithm>

struct Pulse {
  static const int N = 100;           // samples we look at
  static const int PER_SECOND = 25;   // samples a second
  static const long TOUCHED = 50000;  // more infrared than this comes back when skin is on the sensor

  bool connected = false;
  int heartRate = 0, oxygen = 0;  // 0 = no reading

  bool touched() { return connected && infraredNow > TOUCHED; }

  // Call as often as possible: the sensor itself remembers only 1.3 s of samples.
  void update() {
    if (!connected || millis() - lastSample > 1000) connect();  // plugged in now, or fell asleep
    if (!connected) return;
    sensor.check();
    while (sensor.available()) {
      add(sensor.getFIFOIR(), sensor.getFIFORed());
      sensor.nextSample();
      lastSample = millis();
    }
    if (millis() - lastResult >= 500) {
      lastResult = millis();
      calculate();
    }
  }

 private:
  // Keeps the last 5 results. They count only if 3 or more exist and agree; then we use the middle one.
  struct Steady {
    int last[5] = {0}, next = 0, value = 0;
    uint32_t goodAt = 0;

    void add(int result, int maxDifference) {
      last[next] = result;
      next = (next + 1) % 5;
      int good[5], n = 0;
      for (int x : last)
        if (x > 0) good[n++] = x;
      std::sort(good, good + n);
      if (n >= 3 && good[n - 1] - good[0] <= maxDifference) {
        value = good[n / 2];
        goodAt = millis();
      } else if (millis() - goodAt > 6000) {  // a short movement may not wipe a good value
        value = 0;
      }
    }
  };

  MAX30105 sensor;
  uint32_t infrared[N], red[N];
  int filled = 0;
  uint32_t infraredNow = 0, lastSample = 0, lastResult = 0, lastConnect = 0;
  Steady steadyHeart, steadyOxygen;

  void connect() {
    if (millis() - lastConnect < 1000) return;
    lastConnect = millis();
    connected = sensor.begin(Wire, I2C_SPEED_STANDARD);
    // LED brightness 0x3F, average 8 samples, red + infrared, 200 a second (200 / 8 = 25), 411, 4096
    if (connected) sensor.setup(0x3F, 8, 2, 200, 411, 4096);
    lastSample = millis();
    forget();
  }

  void forget() {
    filled = 0;
    heartRate = oxygen = 0;
    steadyHeart = steadyOxygen = Steady();
  }

  void add(uint32_t ir, uint32_t redLight) {
    uint32_t before = infraredNow;
    infraredNow = ir;
    if (ir <= TOUCHED) return forget();  // nobody is touching it
    // No heartbeat changes the light by 3 % between two samples. The finger moved: start again.
    uint32_t jump = ir > before ? ir - before : before - ir;
    if (jump > before / 33) filled = 0;
    if (filled == N) {  // full: move everything one place to the left
      memmove(infrared, infrared + 1, (N - 1) * sizeof(uint32_t));
      memmove(red, red + 1, (N - 1) * sizeof(uint32_t));
      filled--;
    }
    infrared[filled] = ir;
    red[filled] = redLight;
    filled++;
  }

  // Leaves only the beat in `out`. Returns the average light.
  static float clean(const uint32_t* in, float* out) {
    static float noDrift[N];
    float average = 0;
    for (int i = 0; i < N; i++) average += in[i];
    average /= N;
    // the drift at a place = the average of up to 10 neighbours on both sides
    for (int i = 0; i < N; i++) {
      int reach = std::min(10, std::min(i, N - 1 - i));
      float sum = 0;
      for (int k = i - reach; k <= i + reach; k++) sum += in[k] - average;
      noDrift[i] = in[i] - average - sum / (2 * reach + 1);
    }
    // smooth over 3 samples
    float size = 0;
    for (int i = 0; i < N; i++) {
      out[i] = (noDrift[std::max(0, i - 1)] + noDrift[i] + noDrift[std::min(N - 1, i + 1)]) / 3;
      size += fabsf(out[i]) / N;
    }
    // cut off spikes: nothing may be more than 2.5 times the usual size
    for (int round = 0; round < 3; round++) {
      float limit = 2.5f * size;
      size = 0;
      for (int i = 0; i < N; i++) {
        out[i] = constrain(out[i], -limit, limit);
        size += fabsf(out[i]) / N;
      }
    }
    return average;
  }

  // How well the signal fits itself when shifted: 1 = perfectly, 0 = not at all.
  static float repeats(const float* x, int shift) {
    float both = 0, a = 0, b = 0;
    for (int i = 0; i + shift < N; i++) {
      both += x[i] * x[i + shift];
      a += x[i] * x[i];
      b += x[i + shift] * x[i + shift];
    }
    return a > 0 && b > 0 ? both / sqrtf(a * b) : 0;
  }

  void calculate() {
    int rate = 0, spo2 = 0;
    if (filled == N) measure(rate, spo2);
    steadyHeart.add(rate, 15);
    steadyOxygen.add(spo2, 4);
    heartRate = steadyHeart.value;
    oxygen = heartRate ? steadyOxygen.value : 0;  // no oxygen value without a pulse
  }

  void measure(int& rate, int& spo2) {
    static float ir[N], rd[N];
    float irLight = clean(infrared, ir), redLight = clean(red, rd);
    float irSize = 0, redSize = 0, together = 0;
    for (int i = 0; i < N; i++) {
      irSize += ir[i] * ir[i];
      redSize += rd[i] * rd[i];
      together += ir[i] * rd[i];
    }
    if (irSize <= 0 || redSize <= 0) return;
    float strength = 280 * sqrtf(irSize / N) / irLight;  // the beat in % of the light
    if (strength < 0.05f) return;                        // that small: an object, not skin

    // Try every time between beats from 7 samples (214 bpm) to 36 samples (42 bpm).
    const int SHORTEST = 7, LONGEST = 36;
    float fit[LONGEST + 2], best = 0;
    for (int s = SHORTEST - 1; s <= LONGEST + 1; s++) fit[s] = repeats(ir, s);
    auto isPeak = [&](int s) { return fit[s] >= fit[s - 1] && fit[s] >= fit[s + 1]; };
    for (int s = SHORTEST; s <= LONGEST; s++)
      if (isPeak(s)) best = std::max(best, fit[s]);
    if (best < 0.5f) return;
    for (int s = SHORTEST; s <= LONGEST; s++) {
      // Two beats apart fits just as well as one beat apart, so take the first good peak.
      if (!isPeak(s) || fit[s] < 0.8f * best) continue;
      float bend = fit[s - 1] - 2 * fit[s] + fit[s + 1];  // the real peak lies between two samples
      float shift = s + (bend < 0 ? 0.5f * (fit[s - 1] - fit[s + 1]) / bend : 0);
      rate = lroundf(60 * PER_SECOND / shift);
      break;
    }

    float ratio = together / irSize * irLight / redLight;
    float result = -45.06f * ratio * ratio + 30.354f * ratio + 94.845f;  // the sensor maker's curve
    bool beatTogether = together > 0.6f * sqrtf(irSize * redSize);
    if (beatTogether && ratio > 0.2f && result >= 70) spo2 = lroundf(std::min(result, 100.0f));
  }
};
