"""Host checks for the optional standalone platform and SMK camera policy."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

GAME = Path(__file__).resolve().parents[1]
UPSTREAM = Path(os.environ.get("SMK_UPSTREAM", GAME.parent))
INCLUDE = UPSTREAM/"snesrecomp-nds/include"


class RaceLcdTests(unittest.TestCase):
    def test_live_player_count_panel(self):
        program = r"""
#include <assert.h>
#include <string.h>
#include "player_menu.h"

int main(void) {
    uint8_t ram[0x500] = {0}, expected[sizeof ram] = {0};
    // Live Start trace, guest frames 41 (logo), 210 (player count)
    // and 350 (mode selection). Keep the state bytes in address order.
    const uint8_t logo[] = {0, 0, 4, 0, 0x29, 0, 0x1a, 0};
    const uint8_t count[] = {0, 0, 0, 0, 0xd2, 0, 4, 0};
    const uint8_t mode[] = {0, 0, 0, 0, 0x5e, 1, 4, 0};
    memcpy(ram + 0x30, logo, sizeof logo);
    ram[0x70] = 0x9c;  // even a stale panel address must not match
    ram[0x71] = 0x90;
    assert(!SmkPlayerPanel(ram));
    memcpy(ram + 0x30, mode, sizeof mode);
    ram[0x70] = 0xa8;
    assert(!SmkPlayerPanel(ram));
    memcpy(ram + 0x30, count, sizeof count);
    ram[0x70] = 0x9c;
    assert(SmkPlayerPanel(ram));

    ram[0x85] = 0xa1;  // preserve other title choices
    ram[0x301] = 144;
    memcpy(expected, ram, sizeof ram);
    expected[0x85] = 0xa0;
    expected[0x301] = 136;
    for (unsigned i = 0; i < 7; ++i) {
        expected[0x311 + 4*i] = 136;
        expected[0x32d + 4*i] = 224;
    }
    for (unsigned keys = 0; keys < 4096; ++keys) {
        assert(SmkSinglePlayer(ram, keys) == (keys & ~0x34u));
        assert(memcmp(ram, expected, sizeof ram) == 0);
    }
}
"""
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp)/"player-menu"
            subprocess.run(["cc", "-std=c11", "-Wall", "-Werror", "-I", GAME/"port",
                            "-x", "c", "-", "-o", exe], input=program, text=True, check=True)
            subprocess.run([exe], check=True)

    def test_loading_tiles_and_first_frame_handoff(self):
        # Mock the two DS BG memories and registers. A normal packet advances
        # the cursor by up to 32 bytes, including across the ROM bank edge.
        program = r"""
#include <assert.h>
#include <stdint.h>
#include <string.h>
static uint16_t mock_map[32*24], font[96*16], BG_PALETTE[256];
static uint32_t mock_tiles[107*8];
static uint32_t REG_DISPCNT = 1, REG_BG0CNT, REG_BG0CNT_SUB = 3 << 2;
#define BG_MAP_RAM(n) mock_map
#define BG_TILE_RAM(n) mock_tiles
#define BG_TILE_RAM_SUB(n) (assert((n) == 3), font)
#define RGB15(r,g,b) ((r) | ((g)<<5) | ((b)<<10))
#define BG_MAP_BASE(n) ((n)<<8)
#define BG_TILE_BASE(n) ((n)<<2)
#define BG_32x32 0
#define BG_COLOR_16 0
#define DISPLAY_BG0_ACTIVE (1<<8)
#include "loading.h"

int main(void) {
    mock_map[0] = font[11] = BG_PALETTE[16] = mock_tiles[106*8] = 123;
    SmkLoadingStart();
    assert(REG_DISPCNT == (1 | DISPLAY_BG0_ACTIVE));
    assert(!memcmp(mock_tiles, font, sizeof font));
    for (unsigned pos = 0; pos <= 54400; pos += 32) {
        SmkLoadingProgress(pos);
        for (unsigned i = 0; i < 208; ++i) {
            unsigned ch = mock_map[kBar + i/8];
            assert(ch >= kFillTile && ch <= kFillTile + 8);
            unsigned pixel = (mock_tiles[ch*8] >> (4*(i%8))) & 15;
            assert(pixel == (i < pos*208/54336 ? 2 : 1));
        }
    }
    assert(!mock_map[kBar-1] && !mock_map[kBar+26]);
    SmkLoadingEnd();
    assert(REG_DISPCNT == 1 && !REG_BG0CNT && font[11] == 123);
    assert(mock_map[0] == 123 && BG_PALETTE[16] == 123 && mock_tiles[106*8] == 123);
    for (unsigned i=1; i<32*24; ++i) assert(!mock_map[i]);
    for (unsigned i=0; i<106*8; ++i) assert(!mock_tiles[i]);
    for (unsigned i=0; i<16; ++i) assert(!BG_PALETTE[i]);
    return 0;
}
"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root/'nds/arm9').mkdir(parents=True)
            for name in ('background.h', 'video.h'):
                (root/'nds/arm9'/name).touch()
            exe = root/'loading'
            subprocess.run(["cc", "-std=c11", "-Wall", "-Werror", "-I", GAME/"port",
                            "-I", root, "-x", "c", "-", "-o", exe],
                           input=program, text=True, check=True)
            subprocess.run([exe], check=True)

    @unittest.skipUnless((INCLUDE/"snesds_split.h").exists(), "requires split-capable platform")
    def test_irq_entry_exit_and_camera_changes(self):
        program = r"""
#include <assert.h>
#include "race_lcd.h"
#if !SMK_CROP_LCD
#include "race_options.h"

#include "finish_prefetch.h"

static int volume = kSnesDsVolumeMost;
int SnesDs_Volume(void) { return volume; }
void SnesDs_SetVolume(int value) {
    assert(value >= 0 && value <= kSnesDsVolumeMost);
    volume = value;
}

static void tap(SmkRaceOptions *s, bool race, unsigned x, unsigned y) {
    SmkRacePen(s, race, true, true, x, y);
    SmkRacePen(s, race, false, false, 0, 0);
}

static unsigned hints;
bool SnesDs_TryPrefetchRom(uint32_t offset) {
    static const unsigned pages[] = {29, 29, 28, 31, 21};
    assert(hints < 5 && offset == 4096 * pages[hints]);
    return ++hints != 1; // Miss the first window.
}
static void check_prefetch(void) {
    uint8_t ram[0x10c2] = {[0xd0]=2, [0xa6]=6, [0x10c0]=29, [0x10c1]=0x80};
    SmkFinishHints h = {0};
    SmkFinishPrefetch(&h, ram);
    ram[0x10c1] = 0x84;
    ram[0x10c0] = 21;
    SmkFinishPrefetch(&h, ram);
    assert(!hints);
    ram[0x10c0] = 22;
    for (int i=0; i<9; ++i) SmkFinishPrefetch(&h, ram);
    assert(hints == 2);
    for (int i=0; i<20; ++i) SmkFinishPrefetch(&h, ram);
    assert(hints == 3);
    ram[0xa6] = 2;
    for (int i=0; i<20; ++i) SmkFinishPrefetch(&h, ram);
    assert(hints == 5);
    ram[0xd0] = 0;
    SmkFinishPrefetch(&h, ram);
    assert(!h.furthest && !h.next && !h.delay);
    ram[0xd0] = 2;
    SmkFinishPrefetch(&h, ram);
    assert(hints == 5);
}

static void check_options(uint8_t *ram) {
    SnesDsViews v = {0};
    SmkRaceOptions s = {0};
    uint16_t palette[257] = {0}, map[769] = {0};
    uint32_t tile[4097] = {0};
    tile[0] = 0xf;
    ram[0xd0] = 0;
    tap(&s, false, 200, 36);
    tap(&s, false, 200, 64);
    tap(&s, false, 120, 172);
    assert(!SmkOptionsViews(&s, ram, &v) && v.panel && !v.bands && !v.object_x);
    assert(s.modern && s.single && !s.open && !(v.panel_key & kInRace));
    v.panel(v.panel_key, map, tile, palette);
    assert((map[21*32+4] & 1023) == kGlyph + 'V' - 32);
    SmkRacePen(&s, false, true, true, 124, 100);
    assert(volume == 9);
    for (int i=0; i<23; ++i) SmkRacePen(&s, false, true, false, 0, 0);
    assert(volume == 9);
    SmkRacePen(&s, false, true, false, 0, 0);
    assert(volume == 8);
    for (int i=0; i<64; ++i) SmkRacePen(&s, false, true, false, 0, 0);
    assert(!volume);
    SmkRacePen(&s, false, false, false, 0, 0);
    for (int i=0; i<11; ++i) tap(&s, false, 228, 100);
    assert(volume == 10);
    ram[0xd0] = 2;
    assert(!SmkOptionsViews(&s, ram, &v) && v.panel && v.bands && v.object_x);
    for (int i=0; i<2; ++i) {
        SmkRacePen(&s, true, true, true, i ? 190 : 54, 135);
        assert(!s.screen);
        SmkRacePen(&s, true, false, false, 0, 0);
        assert(!SmkOptionsViews(&s, ram, &v) && v.system_panel == (i ? kSnesDsSubOff : kSnesDsSubDebug));
        tap(&s, true, 110, 172);
        assert(!s.screen && s.single && s.open);
    }
    tap(&s, true, 120, 172);
    assert(SmkOptionsViews(&s, ram, &v) && !v.panel && !v.bands);
    tap(&s, true, 200, 36);
    tap(&s, true, 4, 36);
    assert(s.open && s.modern && !s.single);
    unsigned key = kModern | kInRace | (10 << kVolumeShift);
    assert(SmkOptionsViews(&s, ram, &v) && v.panel && v.panel_key == key);
    // The box exchanges columns with a blank patch, including when
    // the converted map is rebuilt from a sparse source update.
    assert(v.text_index(1, 25*32+18) == 25*32+1);
    assert(v.text_index(1, 25*32+22) == 25*32+22);
    for (unsigned bg = 0; bg < 4; ++bg)
        for (unsigned i = 0; i < 4096; ++i) {
            unsigned j = v.text_index(bg, i);
            assert(i / 32 == j / 32 && v.text_index(bg, j) == i);
            if (bg != 1) assert(i == j);
        }
    assert(v.object_x(16, 182, 8, 0x085e) == 14);
    assert(v.object_x(23, 214, 8, 0x08a7) == 46);
    assert(v.object_x(24, 182, 8, 0x085e) == 182);
    assert(v.object_x(16, 182, 16, 0x085e) == 182);
    // Retire the ROUND banner one scanout before its old OAM disappears.
    // Keep the valid banner, lamps, kart pieces and both HUD policies.
    for (int modern = 0; modern <= 1; ++modern) {
        for (int single = 0; single <= 1; ++single) {
            SmkRaceOptions grid = {.modern = modern, .single = single};
            ram[0x226] = 0xfe;
            ram[0x406] = 0xaa;
            SmkOptionsViews(&grid, ram, &v);
            assert(!v.object_x || v.object_x(24, 100, 16, 0x3900) == 100);
            ram[0x406] = 0x55;
            SmkOptionsViews(&grid, ram, &v);
            for (int i=0; i<4; ++i)
                assert(v.object_x(24+i, 100+16*i, 16, 0x3900+2*i) == -16);
            assert(v.object_x(24, 100, 16, 0x3980) == 100);
            assert(v.object_x(24, 101, 16, 0x3900) == 101);
            assert(v.object_x(24, 100, 8, 0x3900) == 100);
            assert(v.object_x(9, 63, 8, 0x28fe) == 63);
            assert(v.object_x(16, 182, 8, 0x085e) == (modern ? 14 : 182));
            ram[0x226] = 0xfd;
            SmkOptionsViews(&grid, ram, &v);
            assert(!v.object_x || v.object_x(24, 100, 16, 0x3900) == 100);
        }
    }
    ram[0x226] = ram[0x406] = 0;
    tap(&s, true, 12, 68);
    assert(!SmkOptionsViews(&s, ram, &v) && v.panel && v.bands && v.object_x);
    assert(v.panel_key == (key | kSingle));
    // Guard panel storage, including the font used by a fatal console.
    v.panel(v.panel_key, map, tile, palette);
    assert(tile[0] == 0xf && !tile[128*8-1] && !tile[4096] && !map[768] && !palette[256]);
    assert((map[4*32+24] & 1023) == kGlyph + 'O' - 32);
    assert((map[8*32+22] & 1023) == kGlyph + 'S' - 32);
    tap(&s, true, 200, 68);
    assert(SmkOptionsViews(&s, ram, &v) && v.panel && !v.bands);
    tap(&s, true, 100, 162);
    assert(SmkOptionsViews(&s, ram, &v) && !v.panel && v.object_x);
    tap(&s, true, 20, 160);
    tap(&s, true, 120, 36);
    tap(&s, true, 120, 68);
    assert(!SmkOptionsViews(&s, ram, &v) && v.panel && !v.text_index && !v.object_x);
    tap(&s, true, 121, 172);
    assert(SmkOptionsViews(&s, ram, &v) && !v.panel && !v.bands);
}
#endif
int main(void) {
    uint8_t ram[0x420] = {0};
    SnesDsViews v;
    assert(!SmkRaceViews(ram, &v));
    ram[0xa6] = 6;
    assert(!SmkRaceViews(ram, &v));
    ram[0xd0] = 2;
    for (unsigned i = 0; i < 8; ++i) {
        ram[0xa6] = i & 1 ? 2 : 6;
        assert(SmkRaceViews(ram, &v));
        assert(v.main.first == 4);
        assert(v.main.rows == (SMK_CROP_LCD ? 96 : 104));
        assert(v.sub.first == 116);
        assert(v.sub.hide == ((i & 1) ? 2 : 0));
        assert(!!v.main.extend == !SMK_CROP_LCD);
        assert(!!v.sub.extend == (!SMK_CROP_LCD && (i & 1)));
        assert(!!v.sub.object_y == (!SMK_CROP_LCD && !(i & 1)));
        if (v.main.extend) {
            assert(v.main.top == 48 && v.main.lead == 12 && v.main.overlay == 2);
            assert(v.main.overlay_y == 8 && v.main.window_y == 40);
            assert(v.main.object_y(182, 80, 8, 0x085e) == 168);
            assert(v.main.object_y(214, 88, 8, 0x08a7) == 176);
            assert(v.main.object_y(182, 80, 16, 0x085e) == 128);
            assert(v.main.object_y(128, 80, 8, 0x085e) == 128);
            assert(v.main.object_y(182, 80, 8, 0x065e) == 128);
            assert(v.main.above_count == 32 && v.main.above);
            assert(v.sub.above == ((i & 1) ? v.main.above : 0));
            assert(v.main.above(8, 0xe63f, 8, 0xfd));
            assert(v.main.above(14, 0xe634, 16, 0x44));
            assert(v.main.above(10, 0xe061, 16, 0x46));
            assert(v.main.above(28, 0xf070, 16, 0x4180));
            assert(!v.main.above(31, 0xe0e0, 16, 0x1a2));
            assert(!v.main.above(29, 0xd663, 16, 0x44));
            assert(!v.main.above(29, 0xe080, 8, 0x180));
            assert(!v.main.above(13, 0xe024, 16, 0xe0));
            assert(!v.sub.overlay_y && !v.sub.window_y);
            // Half the depth, double the horizontal step. Project the
            // foreground without moving the optical centre.
            uint32_t source[104][5] = {0}, extra[40][5];
            source[60][0] = (uint16_t)-112;
            source[103][0] = (uint16_t)-56;
            source[60][2] = 50000 + 128 * 112;
            source[103][2] = 50000 + 128 * 56;
            source[60][3] = 15000;
            source[103][3] = 10000;
            v.main.extend(extra, 40, source);
            for (int j = 0; j < 40; ++j) {
                assert(extra[j][2] + 128 * (int16_t)extra[j][0] == 50000);
                assert(extra[j][3] < (j ? extra[j-1][3] : 10000));
            }
            assert((int16_t)extra[39][0] == -38);
        }
        if (v.sub.object_y)
            assert(v.sub.object_y(0, 31, 16, 32) - v.sub.object_y(0, 15, 16, 0) == 16);
        assert(v.sub.first + v.sub.rows == (SMK_CROP_LCD ? 212 : 220));
    }
#if !SMK_CROP_LCD
    check_options(ram);
    check_prefetch();
#endif
    ram[0xa6] = 0;
    assert(!SmkRaceViews(ram, &v));
    ram[0xa6] = 6;
    ram[0xa4] = 2;
    assert(!SmkRaceViews(ram, &v));
    ram[0xa4] = ram[0xd0] = 0;
    assert(!SmkRaceViews(ram, &v));
    return 0;
}
"""
        with tempfile.TemporaryDirectory() as tmp:
            for crop in [0, 1]:
                exe = Path(tmp)/"race_lcd"
                subprocess.run(["cc", "-std=c11", "-Wall", "-Werror", "-I", GAME/"port",
                                "-I", INCLUDE, f"-DSMK_CROP_LCD={crop}", "-x", "c", "-", "-o", exe],
                               input=program, text=True, check=True)
                subprocess.run([exe], check=True)
