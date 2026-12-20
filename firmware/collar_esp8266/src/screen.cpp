#include "screen.h"

#include <Adafruit_GFX.h>
#include <Adafruit_ST7735.h>
#include <SPI.h>

// 10 MHz: the library's 32 MHz is too fast for jumper wires
struct BeltTft : public Adafruit_ST7735 {
  using Adafruit_ST7735::Adafruit_ST7735;
  void begin(uint32_t) override { Adafruit_ST7735::begin(10000000); }
};
static BeltTft* tft = nullptr;
static uint8_t rotation = 0;

// A full picture is 40 KB, about all the memory this chip has free. So each tile is drawn in one
// colour into a small 1-bit canvas and sent from there: no flicker, at most ~5 ms per tile, and one
// tile per frame so the pulse sensor keeps being read. Tiles + sweep cover every pixel.
struct Tile {
  uint8_t x, y, w, h;
  const char* label;  // "\xF8" is the degree sign
  String value;
  uint16_t color;
  bool dirty;
};
static Tile tiles[TILES] = {
    {0, 0, 128, 18, "", "", C_WHITE, true},            {0, 58, 64, 36, "HEART bpm", "", C_RED, true},
    {64, 58, 64, 36, "SpO2 %", "", C_BLUE, true},      {0, 94, 64, 26, "BODY \xF8" "C", "", C_WHITE, true},
    {64, 94, 64, 26, "AIR \xF8" "C", "", C_WHITE, true}, {0, 120, 64, 26, "HUMIDITY %", "", C_WHITE, true},
    {64, 120, 64, 26, "STEPS", "", C_WHITE, true},     {0, 146, 128, 14, "", "", C_GREY, true},
};
static GFXcanvas1 wide(128, 18), half(64, 36);
static const uint16_t C_LINE = 0x2945;
static const uint8_t LABEL_H = 10;

static const uint32_t FRAME_MS = 40, WAKE_MS = 10000;
static uint32_t messageUntil = 0;  // 0 = none

// ---------------------------------------------------------------- heartbeat sweep
static const uint8_t SWEEP_Y = 18, SWEEP_H = 40, BASE = 28, SWEEP_PX = 3, GAP_PX = 8;
static uint8_t cursorX = 0;
static int8_t lastOffset = 0;
static uint16_t beatPx = 0;  // pixels since the current beat started

// one heartbeat (P wave, QRS spike, T wave), as y offsets per pixel; flat after it
static int8_t beatShape(uint16_t d) {
  static const int8_t qrs[] = {4, -10, -22, -10, 6, 2};  // d = 12..17
  if (d >= 4 && d <= 9) return -lroundf(4 * sinf(PI * (d - 4) / 5));
  if (d >= 12 && d <= 17) return qrs[d - 12];
  if (d >= 22 && d <= 30) return -lroundf(6 * sinf(PI * (d - 22) / 8));
  return 0;
}

static void drawColumn(uint8_t x, int from, int to) {  // rows from..to lit, the rest black; from > to = all black
  uint16_t col[SWEEP_H];
  for (int y = 0; y < SWEEP_H; y++) col[y] = y >= from && y <= to ? C_GREEN : 0;
  tft->startWrite();
  tft->setAddrWindow(x, SWEEP_Y, 1, SWEEP_H);
  tft->writePixels(col, SWEEP_H);
  tft->endWrite();
}

static void advanceSweep(int bpm) {
  // 75 px/s sweep: a beat every 4500/bpm px; at least 34 px so beats never overlap
  uint16_t period = max(34, 4500 / max(bpm, 1));
  for (uint8_t i = 0; i < SWEEP_PX; i++) {
    cursorX = (cursorX + 1) % 128;
    if (++beatPx >= period) beatPx = 0;
    int8_t y = beatShape(beatPx);
    drawColumn(cursorX, BASE + min(y, lastOffset), BASE + max(y, lastOffset));
    drawColumn((cursorX + GAP_PX) % 128, 1, 0);  // clear just ahead of the trace
    lastOffset = y;
  }
}

// ---------------------------------------------------------------- tiles
static void drawTile(Tile& t) {
  GFXcanvas1& c = t.w > 64 ? wide : half;
  bool hasLabel = t.label[0];
  c.fillScreen(0);
  if (hasLabel) {
    c.setTextSize(1);
    c.setCursor((t.w - 6 * (int)strlen(t.label)) / 2, 2);
    c.print(t.label);
  }
  uint8_t top = hasLabel ? LABEL_H : 0, room = t.h - top, size = 3;
  int len = t.value.length();
  while (size > 1 && (8 * size > room || 6 * size * len > t.w - 2)) size--;
  c.setTextSize(size);
  c.setCursor((t.w - 6 * size * len + size) / 2, top + (room - 8 * size + size) / 2);
  c.print(t.value);

  const uint8_t* bits = c.getBuffer();
  const uint8_t stride = (t.w + 7) / 8;
  uint16_t row[128];
  tft->startWrite();
  tft->setAddrWindow(t.x, t.y, t.w, t.h);
  for (uint8_t y = 0; y < t.h; y++) {
    uint16_t ink = y < top ? C_GREY : t.color;
    for (uint8_t x = 0; x < t.w; x++) row[x] = bits[y * stride + x / 8] & (0x80 >> (x & 7)) ? ink : 0;
    if (hasLabel && t.x == 0) row[t.w - 1] = C_LINE;  // grid between the tiles
    if (hasLabel && y == 0)
      for (uint8_t x = 0; x < t.w; x++) row[x] = C_LINE;
    tft->writePixels(row, t.w);
  }
  tft->endWrite();
  t.dirty = false;
}

// The display can't answer, so a loose wire that cut its power goes unnoticed and leaves it asleep.
// Switching it on again every WAKE_MS brings it back; a display that never lost power shows no change.
static void wake() {
  static const uint8_t color16 = 0x05;
  tft->sendCommand(ST77XX_SLPOUT);
  delay(5);
  tft->sendCommand(ST77XX_COLMOD, &color16, 1);
  tft->setRotation(rotation);
  tft->sendCommand(ST77XX_INVOFF);
  tft->sendCommand(ST77XX_NORON);
  tft->sendCommand(ST77XX_DISPON);
  for (Tile& t : tiles) t.dirty = true;
}

// ----------------------------------------------------------------
void screenBegin(int8_t cs, int8_t dc, int8_t rst, uint8_t tab, bool flip) {
  if (tft) return;
  tft = new BeltTft(cs, dc, rst);
  rotation = flip ? 2 : 0;
  tft->initR(tab);
  tft->setRotation(rotation);
  tft->fillScreen(0);
  for (GFXcanvas1* c : {&wide, &half}) {
    c->cp437(true);
    c->setTextWrap(false);
  }
}

void screenSet(ScreenTile tile, const String& value, uint16_t color, const char* label) {
  Tile& t = tiles[tile];
  if (label && label != t.label) {
    t.label = label;
    t.dirty = true;
  }
  if (t.value == value && t.color == color) return;
  t.value = value;
  t.color = color;
  t.dirty = true;
}

void screenLoop(int bpm) {
  static uint32_t lastFrame = 0, lastWake = 0;
  uint32_t now = millis();
  if (!tft || now - lastFrame < FRAME_MS) return;
  lastFrame = now;
  if (messageUntil) {
    if ((int32_t)(now - messageUntil) < 0) return;
    messageUntil = 0;
    tft->fillScreen(0);
    for (Tile& t : tiles) t.dirty = true;
  }
  if (now - lastWake >= WAKE_MS) {
    lastWake = now;
    wake();
  }
  advanceSweep(bpm);
  for (Tile& t : tiles) {
    if (!t.dirty) continue;
    drawTile(t);
    break;
  }
}

static void holdMessage() { messageUntil = (millis() + 10000) | 1; }  // never 0

void screenMessage(const String& text) {
  if (!tft) return;
  tft->fillScreen(0);
  tft->setTextWrap(true);
  tft->setTextColor(C_WHITE);
  tft->setTextSize(2);
  tft->setCursor(0, 8);
  tft->print(text);
  holdMessage();
}

void screenTest() {
  if (!tft) return;
  static const struct {
    const char* name;
    uint16_t color;
  } bars[] = {{"RED", ST77XX_RED}, {"GREEN", ST77XX_GREEN}, {"BLUE", ST77XX_BLUE}, {"WHITE", ST77XX_WHITE}};
  tft->setTextColor(ST77XX_BLACK);
  tft->setTextSize(2);
  for (uint8_t i = 0; i < 4; i++) {
    tft->fillRect(0, 40 * i, 128, 40, bars[i].color);
    tft->setCursor(8, 40 * i + 12);
    tft->print(bars[i].name);
  }
  holdMessage();
}
