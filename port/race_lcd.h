#pragma once
#include "snesds_split.h"

// Perspective scales as 1/(row-21) in each 112-row field. The original
// table ends at row 107. Its distances at rows 64 and 107 are 43 and 86,
// so continuing by n rows adds n/(86+n) of the difference. Work on the
// centre ray to avoid magnifying one-unit errors in PA and PC at x=128.
static inline void SmkNearRoad(uint32_t out[][5], unsigned count,
                               const uint32_t *middle, const uint32_t *last)
{
    int pa = (int16_t)last[0], pc = (int16_t)last[1];
    int da = pa - (int16_t)middle[0], dc = pc - (int16_t)middle[1];
    int dx = (int32_t)(last[2] - middle[2]) + 128 * da;
    int dz = (int32_t)(last[3] - middle[3]) + 128 * dc;
    // The projection is independent of camera heading. Evaluate its
    // weights at compile time to avoid ARM9 divides in the frame loop.
#define WEIGHT(n) (((n) * 4096u + (86 + (n)) / 2) / (86 + (n)))
#define FIVE(n) WEIGHT(n), WEIGHT(n+1), WEIGHT(n+2), WEIGHT(n+3), WEIGHT(n+4)
    static const uint16_t weights[] = {
        FIVE(1), FIVE(6), FIVE(11), FIVE(16), FIVE(21), FIVE(26), FIVE(31), FIVE(36)
    };
#undef FIVE
#undef WEIGHT
    for (unsigned i = 0; i < count; ++i) {
        int f = weights[i];
        int a = (da * f + 2048) >> 12, c = (dc * f + 2048) >> 12;
        out[i][0] = (uint16_t)(pa + a);
        out[i][1] = (uint16_t)(pc + c);
        out[i][2] = last[2] + ((dx * f + 2048) >> 12) - 128 * a;
        out[i][3] = last[3] + ((dz * f + 2048) >> 12) - 128 * c;
    }
}

static inline void SmkExtendRoad(uint32_t out[][5], unsigned count, const uint32_t rows[][5])
{
    SmkNearRoad(out, count, rows[64 - 4], rows[107 - 4]);
}

// The original map already compresses the course vertically. Place
// each marker as a unit on that projection, preserving square pixels.
static inline int SmkMarkerY(int x, int origin, int size, unsigned name)
{
    (void)x;
    int part = size == 16 ? ((name & 32) != 0) ^ ((name >> 15) & 1) : 0;
    int anchor = size == 16 ? 16 - part * 16 : size / 2;
    return ((origin + anchor) * 192 + 52) / 104 - anchor;
}

enum { kRaceTop = 48, kHudDrop = 40 };

// The lives and coin counters occupy two rows of palette-4 characters.
// Move only those slots. Rank is a colour window, shifted separately.
static inline int SmkForwardY(int x, int origin, int size, unsigned name)
{
    const bool counter = size == 8 && ((name >> 9) & 7) == 4 &&
        (origin == 80 || origin == 88) && x >= 182 && x <= 214 && !((x - 182) & 7);
    return origin + kRaceTop + (counter ? kHudDrop : 0);
}

// Slots 8..15 carry the starter, lamps, flags and rescue animation.
// Slots 28..31 also carry splashes and impact fragments. Only the kart
// body should enter from above. $e0e0 parks an unused part even when
// the previous size and tile remain set. Y=$e0 alone is a live position.
static inline bool SmkAbove(unsigned slot, unsigned pos, int size, unsigned name)
{
    if (pos == 0xe0e0) return false;
    unsigned tile = name & 0x1ff;
    if (slot >= 8 && slot < 16)
        return (size == 16 && tile >= 0x40 && tile < 0x90 && tile != 0x80) ||
               (size == 8 && tile >= 0xfb && tile <= 0xfe);
    return slot >= 28 && slot < 32 && size == 16 && tile >= 0x180 && tile < 0x1c0;
}

// The game consumes X. Read its camera selection at the start of the
// one-player race IRQ sequence, leaving menus and other modes alone.
static inline bool SmkRaceActive(const uint8_t *ram)
{
    return ram[0xd0] == 2 && ram[0xa4] == 0 && (ram[0xa6] == 6 || ram[0xa6] == 2);
}

static inline bool SmkRaceViews(const uint8_t *ram, SnesDsViews *views)
{
    if (!SmkRaceActive(ram)) return false;
    bool rear = ram[0xa6] == 2;
#if SMK_CROP_LCD
    *views = (SnesDsViews){.main = {4, 96}, .sub = {116, 96}};
#else
    // Keep the original road and kart pixels square. Add sky above
    // the scenery and project extra foreground below the captured band.
    *views = (SnesDsViews){
        .main = {.first = 4, .rows = 104, .top = kRaceTop, .lead = 12,
                 .overlay = 2, .overlay_y = 8, .window_y = kHudDrop,
                 .extend = SmkExtendRoad, .object_y = SmkForwardY,
                 .above_count = 32, .above = SmkAbove},
        .sub = {.first = 116, .rows = 104, .object_y = SmkMarkerY},
    };
    if (rear) {
        views->sub = (SnesDsView){.first = 116, .rows = 104, .top = kRaceTop,
                                  .lead = 12, .extend = SmkExtendRoad,
                                  .above_count = 32, .above = SmkAbove};
    }
#endif
    // The lower field shares the top HUD map. Its separator and timer
    // are outside the rear camera's scenery layers.
    if (rear) views->sub.hide = 2;
    return true;
}
