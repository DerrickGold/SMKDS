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
    @unittest.skipUnless((INCLUDE/"snesds_split.h").exists(), "requires split-capable platform")
    def test_irq_entry_exit_and_camera_changes(self):
        program = r"""
#include <assert.h>
#include "race_lcd.h"
#if !SMK_CROP_LCD
#include "race_options.h"

static void check_options(uint8_t *ram) {
    SnesDsViews v = {0};
    SmkRaceOptions s = {0};
    assert(SmkOptionsViews(&s, ram, &v) && !v.panel && !v.bands);
    SmkRaceTap(&s, 200, 56);
    assert(s.open && !s.modern && !s.single);
    SmkRaceTap(&s, 4, 60);
    SmkRaceTap(&s, 100, 80);
    assert(!s.modern);
    SmkRaceTap(&s, 120, 60);
    assert(SmkOptionsViews(&s, ram, &v) && v.panel && v.panel_key == kModern);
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
    SmkRaceTap(&s, 12, 90);
    assert(!SmkOptionsViews(&s, ram, &v) && v.panel && v.bands && v.object_x);
    assert(v.panel_key == (kModern | kSingle));
    // Guard panel storage, including the font used by a fatal console.
    uint16_t palette[257] = {0}, map[769] = {0};
    uint32_t tile[4097] = {0};
    tile[0] = 0xf;
    v.panel(v.panel_key, map, tile, palette);
    assert(tile[0] == 0xf && !tile[128*8-1] && !tile[4096] && !map[768] && !palette[256]);
    assert((map[7*32+24] & 1023) == kGlyph + 'O' - 32);
    assert((map[13*32+22] & 1023) == kGlyph + 'S' - 32);
    SmkRaceTap(&s, 200, 106);
    assert(SmkOptionsViews(&s, ram, &v) && v.panel && !v.bands);
    SmkRaceTap(&s, 100, 162);
    assert(SmkOptionsViews(&s, ram, &v) && !v.panel && v.object_x);
    SmkRaceTap(&s, 20, 160);
    SmkRaceTap(&s, 120, 60);
    SmkRaceTap(&s, 120, 110);
    assert(!SmkOptionsViews(&s, ram, &v) && v.panel && !v.text_index && !v.object_x);
    SmkRaceTap(&s, 121, 159);
    assert(SmkOptionsViews(&s, ram, &v) && !v.panel && !v.bands);
}
#endif
int main(void) {
    uint8_t ram[256] = {0};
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
