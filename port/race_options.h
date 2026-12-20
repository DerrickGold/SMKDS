#pragma once
#include "race_lcd.h"

#include "touch_menu.h"

typedef struct {
    bool open, modern, single;
    uint8_t screen, release, repeat;
    int8_t volume_step;
} SmkRaceOptions;

enum { kModern = 1, kSingle = 2, kInRace = 4, kVolumeShift = 3 };

// A fresh touch always wakes the menu first. Screen changes happen on
// release so the activating press cannot dismiss the new display.
static inline void SmkRacePen(SmkRaceOptions *o, bool race, bool down, bool first,
                              unsigned x, unsigned y)
{
    if (!down) {
        if (o->release) o->screen = o->release;
        o->release = 0;
        o->volume_step = 0;
        return;
    }
    if (first) {
        o->volume_step = 0;
        if (o->screen || (race && !o->open && !o->single)) {
            o->screen = kSnesDsSubNormal;
            o->open = true;
            return;
        }
        if (x < 8 || x >= 248) return;
        if (y >= 24 && y < 52) o->modern = !o->modern;
        else if (y >= 56 && y < 84) {
            o->single = !o->single;
            o->open = true;
        } else if (y >= 88 && y < 116) {
            if (x >= 104 && x < 144) o->volume_step = -1;
            if (x >= 208) o->volume_step = 1;
            o->repeat = 24;
        } else if (y >= 120 && y < 152) {
            if (x < 120) o->release = kSnesDsSubDebug;
            if (x >= 136) o->release = kSnesDsSubOff;
        } else if (race && y >= 160 && y < 188) {
            o->single = o->open = false;
        }
    } else {
        if (!o->volume_step || --o->repeat) return;
        o->repeat = 6;
    }
    if (o->volume_step) {
        int step = SnesDs_Volume() + o->volume_step;
        if (step >= 0 && step <= kSnesDsVolumeMost) SnesDs_SetVolume(step);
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

// The race IRQ copies the next upper OAM table at the end of scanout.
// At the second red lamp the game hides the four ROUND pieces in that
// table and reuses their graphics before the old OAM stops displaying.
// Clip only the matching pieces in the stale snapshot, on either layout.
static inline int SmkRetireRoundX(unsigned slot, int x, int size, unsigned name)
{
    unsigned part = slot - 24;
    if (part < 4 && size == 16 && x == 100 + (int)part * 16 &&
        name == 0x3900 + 2 * part) return -size;
    return x;
}

static inline int SmkModernRetireRoundX(unsigned slot, int x, int size, unsigned name)
{
    return SmkRetireRoundX(slot, SmkModernX(slot, x, size, name), size, name);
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
    for (unsigned i = 1; i < 9; ++i)
        map[32 + i] = map[32 + 31 - i] = (kStripe << 12) | kChecks;
    SmkLabel(map, 10, 1, kNight, "RACE OPTIONS");
    for (unsigned i = 0; i < 2; ++i) {
        unsigned y = 3 + i * 4;
        unsigned bank = i || (key & kModern) ? kAqua : kMuted;
        SmkButton(map, 1, y, 19, 3, kCard);
        SmkButton(map, 20, y, 11, 3, bank);
        SmkLabel(map, 3, y + 1, kCard, i ? "Screen layout" : "Modern UI");
        if (i)
            SmkLabel(map, key & kSingle ? 22 : 23, y + 1, bank, key & kSingle ? "SINGLE" : "DUAL");
        else
            SmkLabel(map, key & kModern ? 24 : 23, y + 1, bank, key & kModern ? "ON" : "OFF");
    }
    const unsigned volume = key >> kVolumeShift;
    char digits[] = {'0' + volume % 10, 0};
    SmkButton(map, 1, 11, 30, 3, kCard);
    SmkLabel(map, 3, 12, kCard, "Volume");
    SmkButton(map, 13, 11, 5, 3, kAqua);
    SmkLabel(map, 15, 12, kAqua, "-");
    SmkLabel(map, 21, 12, kCard, volume == 10 ? "10" : digits);
    SmkButton(map, 26, 11, 5, 3, kAqua);
    SmkLabel(map, 28, 12, kAqua, "+");
    SmkButton(map, 1, 15, 14, 4, kMuted);
    SmkButton(map, 17, 15, 14, 4, kMuted);
    SmkLabel(map, 5, 16, kMuted, "Debug");
    SmkLabel(map, 19, 16, kMuted, "Screen off");
    if (key & kInRace) {
        SmkButton(map, 1, 20, 30, 3, kGold);
        if (key & kSingle) SmkLabel(map, 6, 21, kGold, "Return to dual views");
        else SmkLabel(map, 9, 21, kGold, "Back to views");
    } else {
        SmkLabel(map, 4, 21, kStripe, "Views available in race");
    }
}

static inline bool SmkOptionsViews(SmkRaceOptions *options, const uint8_t *ram, SnesDsViews *views)
{
    const bool race = SmkRaceViews(ram, views);
    if (!race) {
        *views = (SnesDsViews){0};
        options->open = false;
    } else if (options->modern) {
        views->text_index = SmkModernCell;
        views->object_x = SmkModernX;
    }
    // $0200 is the upper OAM shadow. Slot 9 holds the middle lamp.
    // $0406 = $55 moves all of slots 24..27 left of the visible field.
    if (race && ram[0x226] == 0xfe && ram[0x406] == 0x55)
        views->object_x = options->modern ? SmkModernRetireRoundX : SmkRetireRoundX;
    views->system_panel = options->screen;
    if (!race || options->open || options->single) {
        views->panel = SmkDrawOptions;
        views->panel_key = (options->modern ? kModern : 0) | (options->single ? kSingle : 0)
                         | (race ? kInRace : 0) | (SnesDs_Volume() << kVolumeShift);
    }
    views->bands = race && options->single;
    return race && !options->single;
}
