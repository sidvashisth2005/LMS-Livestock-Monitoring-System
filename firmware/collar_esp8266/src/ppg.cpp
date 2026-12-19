#include "ppg.h"

#include <Wire.h>

#include "MAX30105.h"
#include "spo2_algorithm.h"  // last: it defines min() and BUFFER_SIZE macros

// 25 samples/s, 4 s window for the Maxim SpO2/HR algorithm
static MAX30105 max102;
static bool running = false;
static const int32_t BUF = 100;
static uint32_t irBuf[BUF], redBuf[BUF];
static int32_t idx = 0;
static bool full = false;
static uint32_t lastSampleMs = 0;

bool ppgBegin() {
  idx = 0;
  full = false;  // a (re)connected sensor starts a fresh 4 s window
  lastSampleMs = millis();
  // standard 100 kHz: the bus is shared with the GY-521 and OLED over jumper wires
  running = max102.begin(Wire, I2C_SPEED_STANDARD);
  // LED 0x1F, average 4, red+IR, 100 sps / 4 = 25 effective sps, pulse width 411, ADC range 4096
  if (running) max102.setup(0x1F, 4, 2, 100, 411, 4096);
  return running;
}

void ppgSample() {
  if (!running) return;
  max102.check();
  while (max102.available()) {
    redBuf[idx] = max102.getFIFORed();
    irBuf[idx] = max102.getFIFOIR();
    max102.nextSample();
    lastSampleMs = millis();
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
  int8_t hv, sv;
  maxim_heart_rate_and_oxygen_saturation(ir, BUF, red, &spo2, &sv, &hr, &hv);
  bool contact = ir[BUF - 1] > 50000;  // no skin contact -> weak IR
  hrOk = contact && hv && hr > 20 && hr < 250;
  spo2Ok = contact && sv && spo2 > 50 && spo2 <= 100;
}

long ppgRaw() { return running ? (long)irBuf[(idx + BUF - 1) % BUF] : -1; }
