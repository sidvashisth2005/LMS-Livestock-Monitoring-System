// The belt's display: 1.8 inch, 128 x 160 dots, colour (ST7735).
//
//   +----------------+
//   |   LMS C001     |   tile 0, the title
//   |  ~~^~~~~^~~~   |   a moving heartbeat line
//   | HEART  | SpO2  |   tiles 1 and 2
//   | BODY   | AIR   |   tiles 3 and 4
//   | HUMID  | STEPS |   tiles 5 and 6
//   |  192.168.1.7   |   tile 7, the status
//   +----------------+
//
// A whole picture needs 40 KB, about all the free memory of this chip. So we draw one tile at a time,
// and only when its text has changed. That also leaves time to read the pulse sensor in between.
#pragma once
#include <Adafruit_GFX.h>
#include <Adafruit_ST7735.h>
#include <Arduino.h>

enum TileName { TITLE, HEART, OXYGEN, BODY, AIR, HUMIDITY, STEPS, BOTTOM, TILE_COUNT };

const uint16_t WHITE = 0xFFFF, GREY = 0x8C71, RED = 0xF986, BLUE = 0x5D9F, GREEN = 0x4FE9, AMBER = 0xFD80, LINE = 0x2945;

// The library's usual speed is too fast for loose wires, so start the display at 10 MHz.
struct SlowDisplay : Adafruit_ST7735 {
  using Adafruit_ST7735::Adafruit_ST7735;
  void begin(uint32_t) override { Adafruit_ST7735::begin(10000000); }
};

class Screen {
 public:
  // "type" is the colour of the tab on the display's protective film: black, red or green.
  void begin(int cs, int dc, const String& type, bool upsideDown) {
    tft = new SlowDisplay(cs, dc, -1);
    tft->initR(type == "red" ? INITR_REDTAB : type == "green" ? INITR_GREENTAB : INITR_BLACKTAB);
    rotation = upsideDown ? 2 : 0;
    tft->setRotation(rotation);
    tft->fillScreen(0);
    canvas.cp437(true);  // has the degree sign, written \xF8
    canvas.setTextWrap(false);
  }

  void set(TileName name, const String& value, uint16_t color, const String& label = "") {
    Tile& tile = tiles[name];
    if (tile.value == value && tile.color == color && tile.label == label) return;
    tile.value = value;
    tile.color = color;
    tile.label = label;
    tile.changed = true;
  }

  // Call often. Moves the heartbeat line on and draws at most one changed tile.
  void update(int beatsPerMinute) {
    if (millis() - lastFrame < 40) return;
    lastFrame = millis();
    if (millis() - lastWake > 10000) wake();
    moveHeartbeat(beatsPerMinute);
    for (Tile& tile : tiles) {
      if (!tile.changed) continue;
      draw(tile);
      break;
    }
  }

 private:
  struct Tile {
    uint8_t x, y, width, height;
    String label, value;
    uint16_t color = WHITE;
    bool changed = true;
  };
  Tile tiles[TILE_COUNT] = {
      {0, 0, 128, 18},  {0, 58, 64, 36},   {64, 58, 64, 36},  {0, 94, 64, 26},
      {64, 94, 64, 26}, {0, 120, 64, 26},  {64, 120, 64, 26}, {0, 146, 128, 14},
  };
  SlowDisplay* tft = nullptr;
  GFXcanvas1 canvas{128, 36};  // a tile is drawn here first, so the display never flickers
  uint32_t lastFrame = 0, lastWake = 0;
  uint8_t rotation = 0, cursor = 0;
  int beatPosition = 0, lastHeight = 0;

  void draw(Tile& tile) {
    tile.changed = false;
    canvas.fillScreen(0);
    int top = 0;
    if (tile.label.length()) {
      top = 10;
      canvas.setTextSize(1);
      canvas.setCursor((tile.width - 6 * (int)tile.label.length()) / 2, 2);
      canvas.print(tile.label);
    }
    // The biggest letters that fit. A letter is 6 x 8 dots times its size.
    int length = tile.value.length(), room = tile.height - top, size = 3;
    while (size > 1 && (8 * size > room || 6 * size * length > tile.width - 2)) size--;
    canvas.setTextSize(size);
    canvas.setCursor((tile.width - 6 * size * length) / 2, top + (room - 8 * size) / 2);
    canvas.print(tile.value);

    uint16_t row[128];
    tft->startWrite();
    tft->setAddrWindow(tile.x, tile.y, tile.width, tile.height);
    for (int y = 0; y < tile.height; y++) {
      for (int x = 0; x < tile.width; x++) {
        bool border = top && (y == 0 || (tile.x == 0 && x == tile.width - 1));
        row[x] = border ? LINE : !canvas.getPixel(x, y) ? 0 : y < top ? GREY : tile.color;
      }
      tft->writePixels(row, tile.width);
    }
    tft->endWrite();
  }

  // Height of the heartbeat line, `position` dots after the beat began (negative = up).
  static int beatShape(int position) {
    static const int spike[] = {4, -10, -22, -10, 6, 2};
    if (position >= 4 && position <= 9) return -4 * sin(PI * (position - 4) / 5);
    if (position >= 12 && position <= 17) return spike[position - 12];
    if (position >= 22 && position <= 30) return -6 * sin(PI * (position - 22) / 8);
    return 0;
  }

  void moveHeartbeat(int beatsPerMinute) {
    int dotsPerBeat = max(34, 4500 / max(beatsPerMinute, 1));  // the line moves 75 dots a second
    for (int i = 0; i < 3; i++) {
      cursor = (cursor + 1) % 128;
      beatPosition = (beatPosition + 1) % dotsPerBeat;
      int height = beatShape(beatPosition);
      tft->drawFastVLine(cursor, 18, 40, 0);
      tft->drawFastVLine(cursor, 46 + min(height, lastHeight), abs(height - lastHeight) + 1, GREEN);
      tft->drawFastVLine((cursor + 8) % 128, 18, 40, 0);  // a gap in front of the line
      lastHeight = height;
    }
  }

  // A loose wire can put the display to sleep without us noticing, so switch it on again now and then.
  void wake() {
    lastWake = millis();
    uint8_t color16 = 0x05;
    tft->sendCommand(ST77XX_SLPOUT);
    delay(5);
    tft->sendCommand(ST77XX_COLMOD, &color16, 1);
    tft->setRotation(rotation);
    tft->sendCommand(ST77XX_NORON);
    tft->sendCommand(ST77XX_DISPON);
    for (Tile& tile : tiles) tile.changed = true;
  }
};
