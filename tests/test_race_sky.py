"""Exercise the native dual-screen sky policy without needing game assets."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

GAME = Path(__file__).resolve().parents[1]
INCLUDE = Path(os.environ.get("SMK_UPSTREAM", GAME.parent))/"snesrecomp-nds/include"


class SkyTests(unittest.TestCase):
    @unittest.skipUnless((INCLUDE/"snesds_split.h").exists(), "needs split LCD support")
    def test_native_sky(self):
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp)/"sky"
            subprocess.run(["cc", "-std=c11", "-Wall", "-Werror", "-I", INCLUDE,
                            "-I", GAME/"port", "-x", "c", "-", "-o", exe],
                           input=PROGRAM, text=True, check=True)
            subprocess.run([exe], check=True)


PROGRAM = r"""
#include <assert.h>
#include "race_sky.h"

static unsigned changed;
bool SnesDs_TextMapChanged(unsigned start, unsigned count) {
    return start <= changed && changed < start + count;
}
bool SnesDs_TextTilesChanged(unsigned start, unsigned count) {
    return start <= changed && changed < start + count;
}
static uint16_t src[4096], map[2][4096], page[1024], pal[2][4096];
static uint32_t tiles[16384], chars[16384];

static void check_rows(unsigned key, unsigned side) {
    // Compare the cached run boundaries to a one-row-at-a-time scan.
    const SmkSky *s = &kSkies[key];
    unsigned lift = s->lift[side];
    uint32_t saved[4] = {0};
    unsigned last = 0, saved_mask = 0, runs = 0;
    for (unsigned y = 0; y < 68; ++y) {
        unsigned bias = y < 36 ? (side ? 48 : 40) : 0;
        unsigned mask = 16 | (y >= 36 ? 6 : !side && y >= 8 && y < 28);
        unsigned orig = mask;
        uint32_t h[] = {0xcc2fc89e, 123, ((bias+28)<<16)|42, ((bias+92)<<16)|88};
        if (y == last) {
            memcpy(saved,h,sizeof h);
            saved_mask = mask;
            unsigned end = y<8 ? 8 : y<28 ? 28 : y<36 ? 36 : y<48 ? 48 : 68;
            last = SmkSkyRun(key,side,y,end,saved,&saved_mask);
            assert(last>y && last<=end);
            ++runs;
        }
        assert(SmkSkyRun(key,side,y,y+1,h,&mask) == y+1);
        assert(!memcmp(h,saved,sizeof h) && mask == saved_mask);
        assert((mask & 17) == (orig & 17) && h[1] == 123 && (h[0]>>16) == 0xcc2f);
        assert(mask & 4);
        if (y < s->rows) {
            assert((h[0]&65535)==0x148b && h[3]==(32u<<16));
        } else {
            assert((h[0]&65535)==0xc89e && (h[3]&65535)==88);
            assert((h[3]>>16) == (key<=kChoco ? 284 : 92));
        }
        if (key==kCastle) {
            assert(mask&2);
            // Simulated source begins at map row 64. Preserve the whole
            // cornice, repeat only straight shafts, and keep the bases.
            unsigned row = y<24 ? 64+y : y<60 ? 288+(y-24)%16 : 28+y;
            assert(((h[2]>>16)+y)==row && (h[2]&65535)==42);
        } else if (key>kChoco) {
            assert(!!(mask&2) == (y+lift>=36 && y+lift<68));
            if (mask&2) assert(h[2]==(((28+lift)<<16)|42));
        } else if (y+lift >= (key==kChoco ? 44 : 36) && y+lift < (key==kPlains ? 52 : 60)) {
            assert((mask&2) && h[2]==(((220+lift)<<16)|88));
        }
    }
    assert(runs<=10);
    if (side) {
        for (unsigned y=0; y<68; ++y) {
            // The map-to-rear handoff can span two displayed frames.
            unsigned bias = y<36 ? 48 : 0;
            unsigned m1=16 | (y<36 ? 0 : 6), m2=m1;
            uint32_t blank[] = {0,0,(bias+69)<<16,(bias+69)<<16};
            uint32_t valid[] = {0,0,(bias-36)<<16,(bias+92)<<16};
            assert(SmkSkyRun(key,1,y,68,blank,&m1) == SmkSkyRun(key,1,y,68,valid,&m2));
            assert(m1==m2 && !memcmp(blank, valid, sizeof blank));
        }
    }
}
int main(void) {
    uint8_t ram[0x126]={0};
    const unsigned ids[] = {7,19,16,17,15,18,1,2,3,0,13,10,12,9,14,11,6,8,4,5};
    const unsigned expected[] = {kCircuit,kPlains,kValley,kCastle,kCircuit,kChoco,
        kValley,kPlains,kCastle,kCircuit,kBeach,kChoco,kLake,kCastle,kCircuit,kPlains,
        kBeach,kValley,kLake,kRainbow};
    const unsigned lifts[][2]={{10,16},{9,16},{16,22},{10,16},{17,22},{22,26},{0,0},{0,0}};
    for (int i=0;i<21;++i) {
        ram[0x124]=i<20 ? ids[i] : 20;
        SnesDsViews v={0};
        SmkSetSky(ram,&v);
        if (i==20) { assert(!v.effect); break; }
        unsigned key=expected[i];
        assert(v.effect && v.effect_key==key);
        for (unsigned e=0;e<2;e++) {
            assert(kSkies[key].lift[e]==lifts[key][e]);
            check_rows(key,e);
        }
        changed=~0u;
        unsigned updates=v.effect->prepare(key,true,src,tiles);
        assert(updates & kSkyRamp);
        assert(!v.effect->prepare(key,false,src,tiles));
        if (key==kRainbow) {
            // Keep blue fading in the same direction as the native strip.
            assert(s_sky.ramp[0] > (16u<<10) && s_sky.ramp[35]==(16u<<10));
            for (int y=1; y<36; ++y) {
                assert(!(s_sky.ramp[y]&1023));
                assert(s_sky.ramp[y]<=s_sky.ramp[y-1]);
            }
        }
        if (key==kCastle) {
            // The first uncovered row of sunset is RGB5(31,6,0).
            assert(kSkies[key].rows==48 && s_sky.ramp[47]==(31|(6<<5)));
            assert((s_sky.ramp[0]&31)>=16);
        }
        assert(s_sky.ramp[0]==kSkies[key].top);
        assert(s_sky.ramp[kSkies[key].rows-1]==kSkies[key].bottom);
    }
    // Each heading can select a different combination of gaps. Only
    // tiles 3/4 are straight. Tile 8 and its mirror are the carved feet.
    for (unsigned half=0;half<2;++half) {
        for (unsigned strip=0;strip<4;++strip) {
            unsigned start=half*1024+(strip*4+3)*32+strip;
            src[start]=3; src[start+1]=4;
            src[start+2]=8; src[start+3]=0x408;
        }
    }
    changed=1024+15*32;
    assert(SmkSkyPrepare(kCastle,false,src,tiles)==kSkyPillars);
    changed=kSkyOverlay+200;
    assert(SmkSkyPrepare(kCastle,false,src,tiles)==kSkyPillars);
    for (unsigned half=0;half<2;++half) {
        for (unsigned i=0;i<8;++i) {
            uint16_t *s=s_sky.overlay[half]+i*32+i/2;
            assert(s[0]==3 && s[1]==4 && !s[2] && !s[3]);
        }
    }
    memset(src,0,sizeof src);
    changed=9;
    tiles[9*16]=0x03020100;
    src[kSkySource+32]=0x140e;
    src[kSkySource+1024+64]=0x409;
    src[kSkySource+1024+65]=0x110;
    assert(SmkSkyPrepare(kChoco,false,src,tiles)==kSkyTiles);
    changed=1024+kSkyLand;
    assert(SmkSkyPrepare(kChoco,false,src,tiles)==kSkyMaps);
    for (int sub=0;sub<2;++sub) {
        SnesDsTextTarget dst={map[0],map[!sub],page,pal[0],pal[1],chars};
        memset(page,0x55,sizeof page);
        SmkSkyUpload(SmkSkyPrepare(kChoco,true,src,tiles),&dst);
        assert(page[127]==0x5555 && page[128]==144 && page[319]==149);
        assert(page[512]==96*257 && page[703]==143*257 && page[704]==0x5555);
        assert(page[1023]==0x5555 && chars[960*16]==0x03000000);
        assert(dst.map1[kSkyOverlay+32]==(0x8400|961));
        assert(dst.map2[kSkyLand+32]==(sub?0x101e:0x901e));
        assert(dst.map2[1024+kSkyLand+64]==(sub?0x1f:0x801f));
        assert(dst.map2[1024+kSkyLand+65]==(sub?0x110:0x8110));
        assert(src[kSkySource+32]==0x140e && tiles[9*16]==0x03020100);
    }
}
"""
