#pragma once
#include <nds/arm9/background.h>
#include <nds/arm9/video.h>
#define SMK_LOADING_BAR 1

// Before the first frame the main engine is idle and its maps are clear.
// Borrow BG0 for the reset transfer. The sub console stays available for
// diagnostics. Only the title and the bar need map entries.
enum { kBar = 13 * 32 + 3, kBarTiles = 26, kCheckTile = 96, kFillTile = 97 };

static void SmkLoadingStart(void)
{
    uint16_t *map = BG_MAP_RAM(0);
    uint32_t *tiles = (uint32_t *)BG_TILE_RAM(1);
    memcpy(tiles, BG_TILE_RAM_SUB((REG_BG0CNT_SUB >> 2) & 15), 96 * 32);
    BG_PALETTE[0] = RGB15(2, 3, 7);
    BG_PALETTE[1] = RGB15(6, 9, 16);
    BG_PALETTE[2] = RGB15(5, 29, 27);
    BG_PALETTE[15] = RGB15(31, 31, 31);
    for (unsigned y = 0; y < 8; ++y) {
        tiles[kCheckTile * 8 + y] = y < 4 ? 0x22220000 : 0x00002222;
        for (unsigned x = 0; x <= 8; ++x)
            tiles[(kFillTile + x) * 8 + y] = 0x11111111u + (x ? 0x11111111u >> ((8 - x) * 4) : 0);
    }
    static const char title[] = "LOADING  AUDIO";
    for (unsigned i = 0; i < kBarTiles; ++i) {
        map[kBar + i] = kFillTile;
        map[kBar - 3 * 32 + i] = i < 5 || i >= 21 ? kCheckTile : 0;
    }
    for (unsigned i = 0; i < sizeof title - 1; ++i) map[10 * 32 + 9 + i] = title[i] - 32;
    REG_BG0CNT = BG_MAP_BASE(0) | BG_TILE_BASE(1) | BG_32x32 | BG_COLOR_16;
    REG_DISPCNT |= DISPLAY_BG0_ACTIVE;
}

// The US reset upload has about 54,320 payload bytes plus headers.
// Scale the acknowledged cursor across banks $82 and $83 to 208 pixels.
static inline void SmkLoadingProgress(unsigned offset)
{
    unsigned pixels = (offset * 208u) / 54336u;
    if (pixels > kBarTiles * 8) pixels = kBarTiles * 8;
    unsigned i = pixels >> 3;
    if (i) BG_MAP_RAM(0)[kBar + i - 1] = kFillTile + 8;
    if (i < kBarTiles) BG_MAP_RAM(0)[kBar + i] = kFillTile + (pixels & 7);
}

static void SmkLoadingEnd(void)
{
    REG_DISPCNT &= ~DISPLAY_BG0_ACTIVE;
    REG_BG0CNT = 0;
    memset(BG_MAP_RAM(0) + 10 * 32, 0, 4 * 32 * 2);
    memset(BG_TILE_RAM(1), 0, (kFillTile + 9) * 32);
    memset(BG_PALETTE, 0, 16 * 2);
}
