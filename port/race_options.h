#pragma once
#include "race_lcd.h"

typedef struct {
    bool open, modern, single;
} SmkRaceOptions;

enum { kModern = 1, kSingle = 2 };

// Called once per pen-down edge. A tap that opens the panel cannot also
// activate the control under it. Layout and HUD choices last until reset.
static inline void SmkRaceTap(SmkRaceOptions *options, unsigned x, unsigned y)
{
    if (!options->open) {
        options->open = true;
        return;
    }
    if (x < 8 || x >= 248) return;
    if (y >= 40 && y < 80) options->modern = !options->modern;
    else if (y >= 88 && y < 128) options->single = !options->single;
    else if (y >= 144 && y < 184) {
        options->single = false;
        options->open = false;
    }
}

// Exchange the four item-box columns with blank cells on the left.
// Timer digits and the other scenery layers retain their coordinates.
static inline unsigned SmkModernCell(unsigned layer, unsigned index)
{
    if (layer == 1 && index >= 24 * 32 && index < 27 * 32) {
        unsigned column = index & 31;
        if (column >= 18 && column < 22) return index - 17;
        if (column >= 1 && column < 5) return index + 17;
    }
    return index;
}

static inline int SmkModernX(unsigned slot, int x, int size, unsigned name)
{
    if (slot >= 16 && slot < 24 && size == 8 && ((name >> 9) & 7) == 4 &&
        x >= 182 && x <= 214) return x - 168;
    return x;
}

// Use the spare text characters above the console's font. The DS text
// backdrop is shared, so give each glyph an opaque colour-1 background.
enum { kSolid = 128, kChecks, kCorner, kGlyph = 132 };
enum { kNight, kCard, kMuted, kAqua, kGold, kStripe };

static inline void SmkLabel(volatile uint16_t *map, unsigned x, unsigned y,
                            unsigned bank, const char *label)
{
    for (; *label; ++label)
        map[y * 32 + x++] = (bank << 12) | (kGlyph + *label - 32);
}

static inline void SmkButton(volatile uint16_t *map, unsigned x, unsigned y, unsigned width,
                             unsigned height, unsigned bank)
{
    unsigned ink = bank << 12;
    for (unsigned row = 0; row < height; ++row) {
        volatile uint16_t *line = map + (y + row) * 32 + x;
        for (unsigned i = 0; i < width; ++i) line[i] = ink | kSolid;
        if (row == 0 || row == height - 1) {
            unsigned corner = ink | kCorner | (row ? 0x800 : 0);
            line[0] = corner;
            line[width - 1] = corner | 0x400;
        }
    }
}

static void SmkDrawOptions(unsigned key, volatile uint16_t *map,
                           volatile uint32_t *tiles, volatile uint16_t *palette)
{
#define COLOUR(r,g,b) ((r) | ((g) << 5) | ((b) << 10))
    enum { navy = COLOUR(2, 3, 7), white = COLOUR(31, 31, 31), aqua = COLOUR(5, 29, 27) };
    static const uint16_t colors[][2] = {
        [kNight] = {navy, white}, [kCard] = {COLOUR(5, 7, 13), white},
        [kMuted] = {COLOUR(9, 11, 17), white}, [kAqua] = {aqua, navy},
        [kGold] = {COLOUR(31, 25, 5), navy}, [kStripe] = {navy, aqua}
    };
#undef COLOUR
    palette[0] = navy;
    for (unsigned i = 0; i < sizeof colors / sizeof *colors; ++i) {
        palette[16 * i + 1] = colors[i][0];
        palette[16 * i + 15] = colors[i][1];
    }
    for (unsigned row = 0; row < 8; ++row) {
        tiles[kSolid * 8 + row] = 0x11111111u;
        tiles[kChecks * 8 + row] = row < 4 ? 0xffff1111u : 0x1111ffffu;
        tiles[kCorner * 8 + row] = row < 3 ? 0x11111111u << (12 - 4 * row) : 0x11111111u;
    }
    for (unsigned i = 0; i < 96 * 8; ++i) tiles[kGlyph * 8 + i] = tiles[i] | 0x11111111u;
    for (unsigned i = 0; i < 32 * 24; ++i) map[i] = 0;
    for (unsigned i = 1; i < 9; ++i) {
        map[2 * 32 + i] = map[2 * 32 + 31 - i] = (kStripe << 12) | kChecks;
    }
    SmkLabel(map, 10, 2, kNight, "RACE OPTIONS");
    for (unsigned i = 0; i < 2; ++i) {
        unsigned y = 5 + i * 6;
        unsigned bank = i || (key & kModern) ? kAqua : kMuted;
        SmkButton(map, 1, y, 30, 5, kCard);
        // Square inset badges keep the rounded corners on the outer card.
        for (unsigned line = y + 1; line < y + 4; ++line)
            for (unsigned x = 20; x < 30; ++x) map[line * 32 + x] = (bank << 12) | kSolid;
        SmkLabel(map, 3, y + 2, kCard, i ? "Screen layout" : "Modern UI");
        if (i)
            SmkLabel(map, key & kSingle ? 22 : 23, y + 2, bank, key & kSingle ? "SINGLE" : "DUAL");
        else
            SmkLabel(map, key & kModern ? 24 : 23, y + 2, bank, key & kModern ? "ON" : "OFF");
    }
    SmkButton(map, 1, 18, 30, 5, kGold);
    if (key & kSingle) SmkLabel(map, 6, 20, kGold, "Return to dual views");
    else SmkLabel(map, 9, 20, kGold, "Back to views");
}

static inline bool SmkOptionsViews(SmkRaceOptions *options, const uint8_t *ram, SnesDsViews *views)
{
    if (!SmkRaceViews(ram, views)) {
        options->open = options->single;
        return false;
    }
    if (options->modern) {
        views->text_index = SmkModernCell;
        views->object_x = SmkModernX;
    }
    if (options->open || options->single) {
        views->panel = SmkDrawOptions;
        views->panel_key = (options->modern ? kModern : 0) | (options->single ? kSingle : 0);
    }
    views->bands = options->single;
    return !options->single;
}
