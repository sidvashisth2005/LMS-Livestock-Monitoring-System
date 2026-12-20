// MAX30102 pulse oximeter (heart rate + SpO2) on the collar's shared I2C bus.
// Same approach as firmware/collar_esp32/src/ppg.cpp, MAX30102 only.
#pragma once
#include <Arduino.h>

bool ppgBegin();  // false if no MAX30102/MAX30105 answers at 0x57; safe to call again
void ppgStop();   // the sensor was unplugged: stop reading it until ppgBegin() succeeds
bool ppgStalled();  // answers on I2C but has sent no samples for 1 s (reset by a power blip)
void ppgSample();  // call as often as possible: the sensor's FIFO holds ~1.3 s of samples
bool ppgReady();   // 4 s of samples collected
// hrOk/spo2Ok false = no trustworthy value (no finger/skin contact, too noisy)
void ppgResult(int32_t& hr, bool& hrOk, int32_t& spo2, bool& spo2Ok);
long ppgRaw();  // latest IR value (contact check and the `raw` command)
void ppgPrint();  // the last result with how good it was
extern bool ppgStream;  // print every sample, to record a pulse

static const long PPG_CONTACT = 50000;  // IR above this: something is on the sensor
