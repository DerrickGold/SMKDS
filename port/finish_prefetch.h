#pragma once
#include "race_lcd.h"

typedef struct {
    uint8_t furthest, next, delay, course;
} SmkFinishHints;

// Learn the checkpoint range during the first four laps. Spread the
// finish sequence reads over spare scanout time on the last lap.
static inline void SmkFinishPrefetch(SmkFinishHints *h, const uint8_t *ram)
{
    const unsigned lap = ram[0x10c1], checkpoint = ram[0x10c0];
    if (!SmkRaceActive(ram) || lap < 0x80 || lap > 0x84 || h->course != ram[0x124]) {
        *h = (SmkFinishHints){.course = ram[0x124]};
        return;
    }
    if (lap < 0x84) {
        if (checkpoint > h->furthest) h->furthest = checkpoint;
        return;
    }
    if (!h->furthest || 4 * checkpoint < 3 * h->furthest) return;
    if (h->delay) {
        --h->delay;
        return;
    }
    // The map shares the first two 4 KiB pages with the rear camera.
    static const uint8_t pages[] = {29, 28, 31, 21};
    if (h->next < (ram[0xa6] == 2 ? 4 : 2) &&
        SnesDs_TryPrefetchRom(pages[h->next] * 4096u)) {
        ++h->next;
        h->delay = 7;
    }
}
