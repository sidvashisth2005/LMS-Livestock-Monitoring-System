// The belt's display: 1.8" 128x160 colour TFT (ST7735) on hardware SPI.
// Everything is on screen at once: title, heartbeat sweep, a tile per reading, and a status line.
#pragma once

#include <Arduino.h>

enum ScreenTile : uint8_t { TILE_TITLE, TILE_HR, TILE_SPO2, TILE_BODY, TILE_AIR, TILE_HUMIDITY, TILE_STEPS, TILE_STATUS, TILES };

// RGB565
static const uint16_t C_WHITE = 0xFFFF, C_GREY = 0x8C71, C_RED = 0xF986, C_BLUE = 0x5D9F, C_GREEN = 0x4FE9,
                      C_AMBER = 0xFD80;

// Panels sold as "1.8 TFT" differ in colour order and by a pixel or two of offset; the sellers tell
// them apart by the colour of the tab on the protective film. Values are the library's INITR_*.
enum ScreenTab : uint8_t { TAB_GREEN = 0, TAB_RED = 1, TAB_BLACK = 2 };

// Takes ~1 s. Uses the SPI pins (clock GPIO14, data GPIO13); rst -1 = wired to the board's reset.
void screenBegin(int8_t cs, int8_t dc, int8_t rst, uint8_t tab, bool flip);
// Drawn by screenLoop if it changed. `label` (a constant string) replaces the tile's name.
void screenSet(ScreenTile tile, const String& value, uint16_t color, const char* label = nullptr);
void screenLoop(int bpm);             // call often: animates the sweep at this heart rate
void screenMessage(const String& t);  // big text for 10 s
void screenTest();                    // named colour bars for 10 s
