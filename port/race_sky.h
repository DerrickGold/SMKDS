#pragma once
#include "snesds_split.h"
#include <string.h>

// Course numbers are the US game's WRAM $0124 IDs, not cup order.
// All heights are native LCD rows. Only the two projected cameras
// have the empty prefix. The course map has no text prefix.
enum { kCircuit, kPlains, kChoco, kBeach, kValley, kRainbow, kLake, kCastle };
static const uint8_t kCourseSky[] = {
    kCircuit, kValley, kPlains, kCastle, kLake, kRainbow, kBeach, kCircuit,
    kValley, kCastle, kChoco, kPlains, kLake, kBeach, kCircuit, kCircuit,
    kValley, kCastle, kChoco, kPlains
};
typedef struct {
    uint16_t top, bottom;
    uint8_t rows, lift[2];
} SmkSky;
#define SKY_RGB(r,g,b) ((r) | ((g) << 5) | ((b) << 10))
static const SmkSky kSkies[] = {
    [kCircuit] = {SKY_RGB(31,20,9), SKY_RGB(31,29,18), 36, {10,16}},
    [kPlains]  = {SKY_RGB(10,17,31), SKY_RGB(20,24,31), 36, {9,16}},
    [kChoco]   = {SKY_RGB(22,4,3), SKY_RGB(31,15,4), 36, {16,22}},
    [kBeach]   = {SKY_RGB(0,2,28), SKY_RGB(10,14,31), 44, {10,16}},
    [kValley]  = {SKY_RGB(0,0,1), SKY_RGB(0,0,17), 36, {17,22}},
    // Continue the original blue-to-black fade upward to a brighter blue.
    [kRainbow] = {SKY_RGB(0,0,24), SKY_RGB(0,0,16), 36, {22,26}},
    [kLake]    = {SKY_RGB(3,5,23), SKY_RGB(10,14,31), 44, {0,0}},
    // Meet the original sunset at row 48 between the extended pillars.
    [kCastle]  = {SKY_RGB(18,1,0), SKY_RGB(31,6,0), 48, {0,0}},
};
#undef SKY_RGB

// The two halves of the 512-pixel map are separate 32x32 blocks.
// Read scenery at y=128..191. Use the lower half (never sampled by
// the race HUD) for clouds or pillars at 256 and landscape at 320.
// The sub engine shares both layers' map, so they must be disjoint.
enum { kSkySource = 16*32, kSkyOverlay = 2048, kSkyLand = 2048+8*32,
       kSkyCells = 8*32, kSkyTile = 960, kSkyRamp = 1, kSkyMaps = 2, kSkyTiles = 4, kSkyPillars = 8 };
static struct {
    uint16_t overlay[2][kSkyCells], land[2][kSkyCells];
    uint32_t tiles[4][16];
    uint16_t ramp[48], white[4];
} s_sky;

static void SmkSkyMaps(unsigned key, unsigned half, const uint16_t *src)
{
    for (unsigned i = 0; i < kSkyCells; ++i) {
        unsigned e = src[i], a = e & 1023, tile = 0;
        if (key == kCircuit && ((a >= 1 && a <= 3) || a == 0x26)) tile = a;
        if (key == kPlains && a >= 0x26 && a <= 0x28) tile = a;
        if (key == kChoco) {
            if (a == 9) tile = kSkyTile;
            if (a == 0xe) tile = kSkyTile + 1;
            if (a == 0xf) tile = kSkyTile + 2;
            if (a == 0x1c) tile = kSkyTile + 3;
        }
        s_sky.overlay[half][i] = tile ? 0x8000 | (e & 0xc00) | tile : 0;
        // Choco Island bakes sunset bands into the cloud tiles. Replace
        // those cells with the matching clear sunset at the same height.
        if (tile) e = key == kChoco ? ((i & 0x60) == 32 ? 0x101e : 0x1f) : 0x4000;
        s_sky.land[half][i] = e;
    }
}

static unsigned SmkSkyPrepare(unsigned key, bool reset, const uint16_t *map, const uint32_t *tiles)
{
    unsigned changes = reset ? kSkyRamp : 0;
    if (reset) {
        const SmkSky *sky = &kSkies[key];
        unsigned last = sky->rows - 1;
        for (unsigned i = 0; i < 48; ++i) {
            unsigned rgb = 0, row = i < last ? i : last;
            for (unsigned s = 0; s < 15; s += 5) {
                unsigned a = (sky->top >> s) & 31, b = (sky->bottom >> s) & 31;
                rgb |= ((a * (last - row) + b * row + last/2) / last) << s;
            }
            s_sky.ramp[i] = rgb;
        }
        s_sky.white[1] = key == kPlains ? 0x7ffd : 0x7fff;
        s_sky.white[2] = key == kPlains ? 0x7ffb : 0x6fff;
        s_sky.white[3] = 0x7fff;
    }
    if (key == kCastle) {
        // Four 32-pixel arch strips have different gaps. Keep only
        // the shaft cells and leave the carved bases at ground level.
        for (unsigned half = 0; half < 2; ++half) {
            unsigned offset = half * 1024;
            if (!reset && !SnesDs_TextMapChanged(offset, 16*32) &&
                !SnesDs_TextMapChanged(offset + kSkyOverlay, kSkyCells)) continue;
            for (unsigned i = 0; i < kSkyCells; ++i) {
                unsigned e = map[offset + (i / 64 * 4 + 3) * 32 + i % 32];
                s_sky.overlay[half][i] = (e == 3 || e == 4) ? e : 0;
            }
            changes |= kSkyPillars;
        }
        return changes;
    }
    if (key > kChoco) return changes;
    for (unsigned half = 0; half < 2; ++half) {
        const unsigned offset = half * 1024;
        if (reset || SnesDs_TextMapChanged(offset + kSkySource, kSkyCells) ||
            SnesDs_TextMapChanged(offset + kSkyOverlay, 2*kSkyCells)) {
            SmkSkyMaps(key, half, map + offset + kSkySource);
            changes |= kSkyMaps;
        }
    }
    if (key == kChoco && (reset || SnesDs_TextTilesChanged(9, 20) ||
                         SnesDs_TextTilesChanged(kSkyTile, 4))) {
        static const uint8_t ids[] = {9, 0xe, 0xf, 0x1c};
        for (unsigned i = 0; i < 4; ++i)
            for (unsigned j = 0; j < 16; ++j) {
                // Only index 3 is cloud. Make indices 1 and 2 transparent.
                uint32_t x = tiles[ids[i]*16 + j];
                s_sky.tiles[i][j] = ((x & (x >> 1)) & 0x01010101u) * 3;
            }
        changes |= kSkyTiles;
    }
    return changes;
}

static void SmkSkyUpload(unsigned changes, const SnesDsTextTarget *dst)
{
    if (changes & kSkyRamp) {
        // Screen block 20 follows the Mode 7 map. The first 256 bytes
        // hold tile-zero fill. Six repeated tiles start at byte 1024.
        for (unsigned i = 0; i < 48; ++i) {
            dst->palette2[96+i] = s_sky.ramp[i];
            for (unsigned x = 0; x < 4; ++x) {
                dst->page[128+i*4+x] = 144 + i/8;
                dst->page[512+i*4+x] = (96+i)*257;
            }
        }
        for (unsigned i = 1; i < 4; ++i) dst->palette1[8*256+i] = s_sky.white[i];
    }
    if (changes & (kSkyMaps | kSkyPillars)) {
        const unsigned bank = dst->map1 == dst->map2 ? 0 : 0x8000;
        for (unsigned h = 0; h < 2; ++h) {
            memcpy((void *)(dst->map1 + h*1024 + kSkyOverlay), s_sky.overlay[h], sizeof s_sky.overlay[h]);
            if (changes & kSkyPillars) continue;
            for (unsigned i = 0; i < kSkyCells; ++i)
                dst->map2[h*1024+kSkyLand+i] = s_sky.land[h][i] | bank;
        }
    }
    if (changes & kSkyTiles)
        memcpy((void *)(dst->tiles + kSkyTile*16), s_sky.tiles, sizeof s_sky.tiles);
}

// Split cached text runs at artwork edges. Keep BG0 (HUD), OBJ, window
// state and both cameras' independent horizontal scrolls untouched.
static unsigned SmkSkyRun(unsigned key, unsigned engine, unsigned y, unsigned end,
                          uint32_t h[4], unsigned *mask)
{
    const SmkSky *sky = &kSkies[key];
    unsigned lift = sky->lift[engine];
    // Above the scenery the platform pinned the scroll to the overlay.
    // Undo that shift only on the layers sampling the original panorama.
    unsigned adjust = y < 36 ? (engine ? 48 : 40) : 0;
    // X can enable the rear field before its first camera scroll.
    // Both layers still contain the map's zero scroll plus the SNES
    // one-line bias. Anchor to complete 32-row scenery strips until
    // the game publishes the heading, or BG2 reads the cloud map.
    if (engine && h[2] == h[3] && h[3] == ((116u + 1 - 48 + adjust) << 16)) {
        h[2] = (adjust - 36u) << 16;
        h[3] = (adjust + 128u - 36u) << 16;
    }
    if (key == kCastle && y < 60) {
        // Keep the whole stone lintel. Repeat a 16-row strip of
        // straight stone below it, then resume the original bases at 60.
        if (y < 24) {
            h[2] += (36u - adjust) << 16;
            if (end > 24) end = 24;
        } else {
            unsigned strip = ((h[2] >> 16) + 36 - adjust) & 96;
            unsigned start = 24 + ((y - 24) & ~15u);
            unsigned next = start == 56 ? 60 : start + 16;
            if (end > next) end = next;
            h[2] = (h[2] & 65535) | ((256 + strip/2 - start) << 16);
        }
        *mask |= 2;
    }
    if (lift) {
        bool mixed = key <= kChoco;
        unsigned first = (key == kChoco ? 44 : 36) - lift;
        unsigned last = (key == kPlains ? 52 : mixed ? 60 : 68) - lift;
        if (y < first) {
            if (first < end) end = first;
        } else if (y < last) {
            if (last < end) end = last;
            h[2] = (mixed ? h[3] + (128u << 16) : h[2]) + ((lift-adjust) << 16);
            *mask |= 2;
        } else if (!mixed) {
            *mask &= ~2u;
        }
        if (mixed && y >= 36) h[3] += 192u << 16;
    }
    if (y < sky->rows) {
        if (sky->rows < end) end = sky->rows;
        h[0] = (h[0] & 0xffff0000u) | 0x148bu; // BG2, 8bpp, char base 2, map 20
        h[3] = 32u << 16;
        *mask |= 4;
    }
    return end;
}

static inline void SmkSetSky(const uint8_t *ram, SnesDsViews *views)
{
    static const SnesDsTextEffect effect = {SmkSkyPrepare, SmkSkyUpload, SmkSkyRun};
    unsigned id = ram[0x124];
    if (id < sizeof kCourseSky && !ram[0x125]) {
        views->effect = &effect;
        views->effect_key = kCourseSky[id];
    }
}
