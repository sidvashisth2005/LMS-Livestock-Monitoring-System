// Heart rate and SpO2 from a few seconds of MAX30102 samples. No Arduino calls, so it runs on a PC too.
//
// The Maxim example algorithm looks for dips in the raw signal, and the smallest shift of a finger moves
// that signal far more than a heartbeat does. Here the slow part is removed first, and the heart rate
// is the delay at which what is left repeats itself best. No clear repetition = no reading.
#pragma once

#include <math.h>
#include <stdint.h>

struct Pulse {
  bool hrOk = false, spo2Ok = false;
  int hr = 0, spo2 = 0;
  float strength = 0;  // size of the beat in % of the light (finger ~0.2-5, an object < 0.05)
  float repeat = 0;    // 0..1, how well the beats match each other
  float ratio = 0;     // red beat / infrared beat, what SpO2 is read from
};

static const int PULSE_N = 100;   // samples in the window
static const int PULSE_FS = 25;   // per second

// Take away the slow part (a ~0.8 s moving average), smooth lightly, and cut off spikes.
inline float pulseClean(const uint32_t* in, float* out) {
  static float hp[PULSE_N];
  float mean = 0;
  for (int i = 0; i < PULSE_N; i++) mean += in[i];
  mean /= PULSE_N;
  for (int i = 0; i < PULSE_N; i++) {
    int h = i < PULSE_N - 1 - i ? i : PULSE_N - 1 - i;  // symmetric, so a steady drift cancels at the ends too
    if (h > 10) h = 10;
    float s = 0;
    for (int k = i - h; k <= i + h; k++) s += in[k] - mean;
    hp[i] = in[i] - mean - s / (2 * h + 1);
  }
  float avg = 0;
  for (int i = 0; i < PULSE_N; i++) {
    int a = i ? i - 1 : i, b = i < PULSE_N - 1 ? i + 1 : i;
    out[i] = (hp[a] + hp[i] + hp[b]) / 3;
    avg += fabsf(out[i]);
  }
  avg /= PULSE_N;
  for (int pass = 0; pass < 3; pass++) {  // each pass the spike counts less in the average
    float lim = 2.5f * avg;
    avg = 0;
    for (int i = 0; i < PULSE_N; i++) {
      if (out[i] > lim) out[i] = lim;
      if (out[i] < -lim) out[i] = -lim;
      avg += fabsf(out[i]);
    }
    avg /= PULSE_N;
  }
  return mean;
}

inline float pulseMatch(const float* x, int lag) {  // correlation of the signal with itself, `lag` later
  float ab = 0, aa = 0, bb = 0;
  for (int i = 0; i + lag < PULSE_N; i++) {
    ab += x[i] * x[i + lag];
    aa += x[i] * x[i];
    bb += x[i + lag] * x[i + lag];
  }
  return aa > 0 && bb > 0 ? ab / sqrtf(aa * bb) : 0;
}

inline Pulse pulseFrom(const uint32_t* ir, const uint32_t* red) {
  static float x[PULSE_N], y[PULSE_N];
  Pulse p;
  float dcIr = pulseClean(ir, x), dcRed = pulseClean(red, y);
  float xx = 0, yy = 0, xy = 0;
  for (int i = 0; i < PULSE_N; i++) {
    xx += x[i] * x[i];
    yy += y[i] * y[i];
    xy += x[i] * y[i];
  }
  if (xx <= 0 || yy <= 0 || dcIr <= 0 || dcRed <= 0) return p;
  p.strength = 100 * 2.8f * sqrtf(xx / PULSE_N) / dcIr;

  static const int LO = 7, HI = 36;  // 214 .. 42 bpm
  float r[HI + 2];
  float best = 0;
  for (int l = LO - 1; l <= HI + 1; l++) r[l] = pulseMatch(x, l);
  for (int l = LO; l <= HI; l++)
    if (r[l] >= r[l - 1] && r[l] >= r[l + 1] && r[l] > best) best = r[l];
  p.repeat = best;
  if (best < 0.5f || p.strength < 0.05f) return p;
  for (int l = LO; l <= HI; l++) {
    // every second beat matches as well as every beat: take the shortest delay that is nearly as good
    if (r[l] < r[l - 1] || r[l] < r[l + 1] || r[l] < 0.8f * best) continue;
    float bend = r[l - 1] - 2 * r[l] + r[l + 1];
    float lag = l + (bend < 0 ? 0.5f * (r[l - 1] - r[l + 1]) / bend : 0);
    p.hr = (int)lroundf(60 * PULSE_FS / lag);
    p.hrOk = true;
    break;
  }
  // SpO2: how strongly the red light beats compared with the infrared, when they beat together
  p.ratio = xy / xx * dcIr / dcRed;
  float s = -45.06f * p.ratio * p.ratio + 30.354f * p.ratio + 94.845f;  // Maxim's curve for this sensor
  p.spo2 = (int)lroundf(s > 100 ? 100 : s);
  p.spo2Ok = p.hrOk && p.ratio > 0.2f && xy > 0.6f * sqrtf(xx * yy) && p.spo2 >= 70;
  return p;
}
