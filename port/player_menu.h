#pragma once
#include <stdbool.h>
#include <stdint.h>

// The US title code at $85:823a interprets a zero $2e on cold boot
// as two players. Bit 0 of $85 selects that branch throughout setup.
// Limit this to the player-count panel, including its opening and
// closing animations. Other panels reuse the same objects and keys.
static inline bool SmkPlayerPanel(const uint8_t *ram)
{
    return ram[0x36] == 4 && ram[0x70] == 0x9c && ram[0x71] == 0x90;
}

static inline uint32_t SmkSinglePlayer(uint8_t *ram, uint32_t pad)
{
    ram[0x85] &= ~1u;
    // Centre the cursor and seven 1P glyphs. Park the second row
    // outside the display in the game's shadow OAM before DMA.
    ram[0x301] = 136;
    for (unsigned i = 0; i < 7; ++i) {
        ram[0x311 + 4*i] = 136;
        ram[0x32d + 4*i] = 224;
    }

    // $85:8720 accepts Select, Up and Down. Preserve confirm and back.
    return pad & ~((1u << 2) | (1u << 4) | (1u << 5));
}
