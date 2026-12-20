#include "ppg.h"

#include <Wire.h>

#include "MAX30105.h"
#include "pulse_math.h"

// 25 samples/s, 4 s window (pulse_math.h)
static MAX30105 max102;
static bool running = false;
static const int32_t BUF = PULSE_N;
static uint32_t irBuf[BUF], redBuf[BUF];
static int32_t idx = 0;
static bool full = false;
static uint32_t lastSampleMs = 0;
static Pulse last;
bool ppgStream = false;
static uint32_t lastIr = 0;

bool ppgBegin() {
  idx = 0;
  full = false;  // a (re)connected sensor starts a fresh 4 s window
  lastSampleMs = millis();
  // standard 100 kHz: the bus is shared with the GY-521 over jumper wires
  running = max102.begin(Wire, I2C_SPEED_STANDARD);
  // LED 0x3F (12.5 mA: a light touch gives a beat of only ~0.1 %), average 8, red+IR, 200 sps / 8 = 25
  // effective sps, pulse width 411, ADC range 4096
  if (running) max102.setup(0x3F, 8, 2, 200, 411, 4096);
  return running;
}

void ppgSample() {
  if (!running) return;
  max102.check();
  while (max102.available()) {
    uint32_t before = lastIr;
    redBuf[idx] = max102.getFIFORed();
    irBuf[idx] = lastIr = max102.getFIFOIR();
    max102.nextSample();
    lastSampleMs = millis();
    if (ppgStream) Serial.printf("P,%u,%u\n", (unsigned)irBuf[idx], (unsigned)redBuf[idx]);
    // Start the 4 s again at the touch, and when the finger shifts: no beat moves the light 3 % in 40 ms.
    uint32_t jump = lastIr > before ? lastIr - before : before - lastIr;
    if (lastIr <= PPG_CONTACT || jump > before / 33) {
      idx = 0;
      full = false;
      continue;
    }
    if (++idx >= BUF) {
      idx = 0;
      full = true;
    }
  }
}

void ppgStop() {
  running = false;
  full = false;
}

// At 25 samples/s a silent second means the sensor lost its settings (a power blip on a loose
// wire resets it to idle) even though it still answers on I2C.
bool ppgStalled() { return running && millis() - lastSampleMs > 1000; }

bool ppgReady() { return running && full; }

void ppgResult(int32_t& hr, bool& hrOk, int32_t& spo2, bool& spo2Ok) {
  hr = spo2 = 0;
  hrOk = spo2Ok = false;
  if (!ppgReady()) return;
  // the algorithm wants the buffer in time order starting at the oldest sample
  static uint32_t ir[BUF], red[BUF];
  for (int32_t i = 0; i < BUF; i++) {
    ir[i] = irBuf[(idx + i) % BUF];
    red[i] = redBuf[(idx + i) % BUF];
  }
  last = pulseFrom(ir, red);
  hr = last.hr;
  hrOk = last.hrOk;
  spo2 = last.spo2;
  spo2Ok = last.spo2Ok;
}

void ppgPrint() {
  Serial.printf("pulse: strength=%.2f%% repeat=%.2f ratio=%.2f hr=%d%s spo2=%d%s\n", last.strength, last.repeat, last.ratio,
                last.hr, last.hrOk ? "" : "?", last.spo2, last.spo2Ok ? "" : "?");
}

long ppgRaw() { return running ? (long)lastIr : -1; }
