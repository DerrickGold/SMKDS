#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "snesrecomp/game/cpu.h"
#include "snesrecomp/game/generated_support.h"
#include "snesrecomp/game/runtime.h"
#include "snesrecomp/game/trace.h"
#include "snesrecomp/runner/events.h"
#include "snesrecomp/dsp1_program.h"
#include "snes/snes.h"
#include "snes/ppu.h"
#include "snes/dma.h"
#include "snes/cart_map.h"
#include "snes/dsp1.h"
#include "snes/saveload.h"
#include "runner/runner_state_internal.h"
#include "compact_v2.h"

extern const SrDsp1Program g_sr_dsp1_program;
extern SrEventMask g_sr_runner_event_mask;

static Snes snes;
static Cart cart;
static uint8 rom[0x80000], firmware[8192];
#if defined(SNESDS_PACKED_IR_BYTES)
unsigned char test_records[SNESDS_PACKED_IR_BYTES];
#elif !defined(SNESRECOMP_REGION_TEST)
#error "The race HLE test requires packed records"
#endif
static int enabled, visits, allowed;
static unsigned address, trial;
static void fail(const char *reason)
{
    fprintf(stderr, "%06x case %u pass %d: %s\n", address, trial, enabled, reason);
    exit(1);
}

static bool is_walk(void)
{
    return address == 0x80bae9 || address == 0x80bb7e;
}

enum {
    WALK_CASES = 512, FRONT_ITEMS = 192, REAR_FRAMES = 320, REAR_CLIPPED = 80,
    REAR_GUARDS = REAR_FRAMES + REAR_CLIPPED + 48,
    REAR_OBJECTS = REAR_GUARDS + 17 * 8,
    REAR_PLAYERS = REAR_OBJECTS + 35 * 8,
    REAR_ITEMS = REAR_PLAYERS + 0x160,
    REAR_MIXED = REAR_ITEMS + 16 * 8,
    REAR_CASES = REAR_MIXED + 128
};
static unsigned rear_calls, rear_selector, rear_count, rear_rejected;

static bool item_or_rear_walk(void)
{
    return is_walk() && trial >= WALK_CASES;
}

static unsigned callback_count[2], callback_limit;
static struct {
    CpuState cpu;
    uint8 low[0x2000];
    uint32 pc;
} callbacks[16];

static void compare_callback(CpuState *cpu, uint32 pc)
{
    unsigned i = callback_count[enabled]++;
    if (i >= callback_limit || (enabled && i >= callback_count[0])) fail("extra object callback");
    if (!enabled) {
        callbacks[i].cpu = *cpu;
        memcpy(callbacks[i].low, cpu->ram, sizeof callbacks[i].low);
        callbacks[i].pc = pc;
    } else {
        const CpuState *before = &callbacks[i].cpu;
        if (pc != callbacks[i].pc) fail("changed callback order");
        if (memcmp(callbacks[i].low, cpu->ram, sizeof callbacks[i].low))
            fail("memory at object callback");
        if (memcmp(before, cpu, sizeof *cpu)) {
            fprintf(stderr, "callback %u P %02x / %02x X %04x / %04x Y %04x / %04x A %04x / %04x\n",
                i, before->P, cpu->P, before->X, cpu->X, before->Y, cpu->Y, before->A, cpu->A);
            fail("registers at object callback");
        }
    }
}

static int sprite_calls[2];
static void put(uint8 *p, unsigned v);
typedef bool (*Guard)(CpuState *, RecompCompiledEntry);
static bool probe(CpuState *cpu, RecompCompiledEntry entry, Guard guard)
{
    if (address == 0x80801f && entry.entry_pc24 == 0x8083c9) return false;
    if (is_walk() && entry.entry_pc24 != address) {
        if (item_or_rear_walk()) {
            if (address == 0x80bb7e && trial >= WALK_CASES + REAR_MIXED &&
                entry.entry_pc24 == 0x80c70d) {
                if (enabled) fail("mixed walk did not fold the first kart");
                return false;
            }
            /* $CC89 has no hook, so watch the player's icon handoff.
             * Keep child hooks off to run unfused suffixes as generated. */
            if (entry.entry_pc24 == rear_selector ||
                entry.entry_pc24 == 0x80c70d || entry.entry_pc24 == 0x80e509) {
                if (entry.entry_pc24 != rear_selector) fail("wrong rear list");
                ++rear_calls;
                if (callback_limit) compare_callback(cpu, entry.entry_pc24);
            }
            return false;
        }
        if (trial & 256) {
            if (enabled) fail("fixed list was not folded");
            return false;
        }
        compare_callback(cpu, entry.entry_pc24);
        return false;
    }
    if (visits && entry.entry_pc24 != address &&
        (address == 0x80877b || address == 0x80a2a3 || address == 0x808e60 || address == 0x808e91)) {
        /* Compare original state at every changed sprite, collision and
         * zone event, and at the first pace passes after the grid loop.
         * The fully folded children have no callback in the second pass. */
        if (address == 0x80a2a3) {
            if (entry.entry_pc24 == 0x80ad48 && !guard(cpu, entry))
                compare_callback(cpu, entry.entry_pc24);
            if (entry.entry_pc24 == 0x80ad5e) compare_callback(cpu, entry.entry_pc24);
        } else if (!guard(cpu, entry)) compare_callback(cpu, entry.entry_pc24);
        return false;
    }
    if (address == 0x80cca1 && (sprite_calls[enabled] ||
        (entry.entry_pc24 >= 0x80bc1c && entry.entry_pc24 <= 0x80bd76))) {
        /* $C45E can hand off directly to an icon. Only the outer entry
         * survives folding, so compare the handoff once per sprite. */
        if (!callback_count[enabled]) compare_callback(cpu, entry.entry_pc24);
        return enabled && guard(cpu, entry);
    }
    if (visits++) {
        if (is_walk() && !guard(cpu, entry)) return false;
        if (enabled) fail("unexpected fallback inside a fused suffix");
        return false;
    }
    if (entry.entry_pc24 != address) fail("unexpected entry");
    allowed = guard(cpu, entry);
    if (!enabled || !allowed) return false;
    CpuState tmp = *cpu;
    tmp.ram++;
    if (guard(&tmp, entry)) fail("unaligned RAM base");
    tmp = *cpu;
    tmp.emulation = 1;
    if (guard(&tmp, entry)) fail("emulation mode");
    tmp = *cpu;
    tmp.PB ^= 1;
    if (guard(&tmp, entry)) fail("wrong program bank");
    tmp = *cpu;
    tmp.D = 1;
    if (guard(&tmp, entry)) fail("nonzero direct page");
    tmp = *cpu;
    tmp._flag_D = 1;
    if (guard(&tmp, entry)) fail("decimal arithmetic");
    tmp = *cpu;
    tmp.DB = 0x7e;
    if (guard(&tmp, entry)) fail("unmapped data bank");
    tmp = *cpu;
    tmp.x_flag = 1;
    if (guard(&tmp, entry)) fail("narrow index");
    tmp = *cpu;
    tmp.m_flag = 1;
    if (guard(&tmp, entry)) fail("narrow accumulator");
    g_sr_runner_event_mask = SR_EVENT_MASK_MEMORY_WRITE;
    if (guard(cpu, entry)) fail("observed writes");
    g_sr_runner_event_mask = SR_EVENT_MASK_REGISTER_ACCESS;
    if (guard(cpu, entry)) fail("observed registers");
    g_sr_runner_event_mask = 0;
    if (address == 0x808abb || address == 0x80801f || address == 0x80f68d ||
        address == 0x8083c9 || address == 0x808e01 || address == 0x81ba4a) {
        g_sr_runner_event_mask = SR_EVENT_MASK_DMA;
        if (guard(cpu, entry)) fail("observed DMA");
        g_sr_runner_event_mask = 0;
    }
    if (address == 0x819751 || address == 0x8196e3) {
        /* A wrapped distance of -4 through +3 is a real contact.
         * Force both axes inside that range, including both edges. */
        uint8 *r = cpu->ram;
        static uint8 saved[0x2000];
        memcpy(saved, r, sizeof saved);
        put(r + 0xb2, 0x1000);
        put(r + 0x1002, 0x1100);
        put(r + 0x1102, 0xb0);
        put(r + 0x1da0, 0x1100);
        put(r + 0x1da2, 0);
        put(r + 0xd28, 1);
        put(r + 0x1f14, 0);
        put(r + 0x1106, 0x100);
        put(r + 0x1118, (trial & 7) - 4);
        put(r + 0x111c, ((trial >> 3) & 7) - 4);
        if (guard(cpu, entry)) fail("real kart contact");
        memcpy(r, saved, sizeof saved);
    }
    if (address == 0x80801f || address == 0x808abb) {
        uint8 *phase = cpu->ram + (address == 0x80801f ? 0xd0 : 0x172);
        uint8 old = *phase;
        *phase = address == 0x80801f ? 6 : 4;
        if (guard(cpu, entry)) fail("special raster branch");
        *phase = old;
    }
    if (address == 0x81ba4a) {
        uint8 *slot = cpu->ram + (cpu->ram[0x34] & 1 ? 0xd00 : 0xd02);
        uint8 old[6];
        memcpy(old, slot, sizeof old);
        slot[4] = 0;
        put(slot, 0x2100);
        if (guard(cpu, entry)) fail("HUD DMA from IO");
        memcpy(slot, old, sizeof old);
    }
    if (address == 0x80c91c || address == 0x80cd1c) {
        uint8 *special = cpu->ram + (address == 0x80c91c ? 0x101f : 0x108e);
        *special = 1;
        if (guard(cpu, entry)) fail("special visibility");
        *special = 0;
    }
    if (address == 0x80c309 || address == 0x80c3c4 || address == 0x80c45e) {
        tmp = *cpu;
        tmp.X = 0x2100;
        if (guard(&tmp, entry)) fail("sprite table in IO");
    }
    if (address == 0x80fa5a) {
        uint8 *obj = cpu->ram + cpu->X;
        uint8 saved[0x22];
        memcpy(saved, obj, sizeof saved);
        memset(obj, 0, sizeof saved);
        obj[0x1c] = 1;
        uint8 *type = cpu->ram + 0xb00 + cpu->ram[0x10000];
        uint8 old = *type;
        *type = 0x80;
        if (guard(cpu, entry)) fail("special terrain");
        *type = old;
        memcpy(obj, saved, sizeof saved);
    }
    if (is_walk()) {
        unsigned low = cpu->ram[0xff0];
        cpu->ram[0xff0] |= 1;
        if (guard(cpu, entry)) fail("unaligned list cursor");
        cpu->ram[0xff0] = low;
        uint8 hi = cpu->ram[0xff5];
        cpu->ram[0xff5] = 0x21;
        if (guard(cpu, entry)) fail("list outside WRAM");
        cpu->ram[0xff5] = hi;
    }
    if (address == 0x80861a || address == 0x808621) {
        unsigned v = address == 0x808621 ? 2 : 0;
        uint8 saved[2] = {cpu->ram[0xa4 + v], cpu->ram[0xa8 + v]};
        cpu->ram[0xa4 + v] = 2;
        cpu->ram[0xa8 + v] |= 1;
        if (guard(cpu, entry)) fail("unaligned camera target");
        cpu->ram[0xa4 + v] = saved[0];
        cpu->ram[0xa8 + v] = saved[1];
    }
    if (address == 0x80b1be) {
        uint8 *obj = cpu->ram + cpu->X;
        obj[0xa0] = 2;
        if (guard(cpu, entry)) fail("airborne driver");
        obj[0xa0] = 0;
        obj[0xe3] ^= 8;
        if (guard(cpu, entry)) fail("driver status change");
        obj[0xe3] ^= 8;
        obj[0xc4] ^= obj[0xc4] & 4 ? 0x20 : 0x10;
        if (guard(cpu, entry)) fail("special control path");
        obj[0xc4] ^= obj[0xc4] & 4 ? 0x20 : 0x10;
    }
    if (!is_walk() && address != 0x80e509 && address != 0x80cca1 &&
        address != 0x80c730 && address != 0x80c70d && address != 0x80c128 &&
        address != 0x80c7ba && address != 0x80c7f2) {
        tmp = *cpu;
        tmp.S++;
        if (guard(&tmp, entry)) fail("unbalanced return");
    }
    if (address == 0x80890d) {
        uint8 *zone = cpu->ram + cpu->X + 0xdc;
        *zone ^= 1;
        if (guard(cpu, entry)) fail("zone transition");
        *zone ^= 1;
    }
    if (address == 0x80879a) {
        uint8 *r = cpu->ram;
        uint8 saved[256];
        memcpy(saved, r + cpu->X, sizeof saved);
        memset(r + cpu->X, 0, sizeof saved);
        r[cpu->X + 0xea] = 0x80;
        r[0x1095] = 0x10;
        if (guard(cpu, entry)) fail("vehicle interaction");
        memcpy(r + cpu->X, saved, sizeof saved);
    }
    if (address == 0x808e01) {
        uint8 old = cpu->ram[0x4a];
        cpu->ram[0x4a] = 7;
        if (guard(cpu, entry)) fail("partial descriptor");
        cpu->ram[0x4a] = old;
    }
    if (address == 0x808f82 || address == 0x808eed) {
        uint8 *kart = cpu->ram + 0x1000 + 256 * cpu->A;
        uint8 saved = kart[0x10];
        kart[0x10] = 1;
        kart[address == 0x808eed ? 0x30 : 0x36] ^= 1;
        if (guard(cpu, entry)) fail("changed sprite");
        kart[address == 0x808eed ? 0x30 : 0x36] ^= 1;
        kart[0x10] = saved;
    }
    if (address == 0x80c128) {
        cpu->ram[0x3c] ^= 1;
        if (guard(cpu, entry)) fail("unaligned sprite buffer");
        cpu->ram[0x3c] ^= 1;
    }
    if (address == 0x80af8f) {
        uint8 *obj = cpu->ram + cpu->X;
        obj[0xe3] ^= 2;
        if (guard(cpu, entry)) fail("special steering");
        obj[0xe3] ^= 2;
        obj[0xc9] ^= 1;
        if (guard(cpu, entry)) fail("steering table bounds");
        obj[0xc9] ^= 1;
        tmp = *cpu;
        tmp.X++;
        if (guard(&tmp, entry)) fail("unaligned vehicle");
    }
    if (address == 0x80877b) {
        tmp = *cpu;
        tmp.S = 0x1040;
        if (guard(&tmp, entry)) fail("stack aliases karts");
    }
    if (address == 0x80ad5e) {
        uint8 *obj = cpu->ram + cpu->X;
        obj[0x10] |= 1;
        if (guard(cpu, entry)) fail("alternate terrain vector");
        obj[0x10] &= ~1;
        obj[0xac] = 2;
        if (guard(cpu, entry)) fail("alternate pace handler");
        obj[0xac] = 0;
        obj[0xc9] = 1;
        if (guard(cpu, entry)) fail("pace table overrun");
        obj[0xc9] = 0;
    }
    if (address == 0x80a2a3) {
        uint8 *obj = cpu->ram + 0x1700;
        obj[0x11] ^= 0x80;
        if (guard(cpu, entry)) fail("player in first grid slot");
        obj[0x11] ^= 0x80;
        obj[0x11] ^= 0x40;
        if (guard(cpu, entry)) fail("inactive first opponent");
        obj[0x11] ^= 0x40;
    }
    if (address == 0x808e60 || address == 0x808e91) {
        cpu->ram[0x4b] = 1;
        if (guard(cpu, entry)) fail("invalid transfer cursor");
        cpu->ram[0x4b] = 0;
    }
    if (address == 0x80ad48) {
        uint8 *obj = cpu->ram + cpu->X;
        obj[0xa0] = 2;
        if (guard(cpu, entry)) fail("opponent is airborne");
        obj[0xa0] = 0;
        obj[0xe0] ^= 1;
        if (guard(cpu, entry)) fail("opponent event");
        obj[0xe0] ^= 1;
        obj[0x12] ^= 1;
        if (guard(cpu, entry)) fail("invalid palette index");
        obj[0x12] ^= 1;
    }
    if (address == 0x80cca1) {
        tmp = *cpu;
        tmp.X = 0xcc33;
        if (guard(&tmp, entry)) fail("different list");
        tmp = *cpu;
        tmp.S = 0x1e46;
        if (guard(&tmp, entry)) fail("display stack aliases data");
        uint8 item = cpu->ram[0xd71];
        cpu->ram[0xd71] = 0x90;
        if (guard(cpu, entry)) fail("item animation");
        cpu->ram[0xd71] = item;
        const unsigned offsets[] = {0xad, 0x1010, 0x1e96, 0x1052, 0x1070,
                                    0x101f, 0x10a0, 0x10e2, 0x1086};
        const uint8 changes[] = {0x80, 0x20, 1, 1, 1, 1, 2, 0x20, 1};
        for (unsigned i = 0; i < sizeof changes; ++i) {
            cpu->ram[offsets[i]] ^= changes[i];
            if (guard(cpu, entry)) fail("unhandled display-list branch");
            cpu->ram[offsets[i]] ^= changes[i];
        }
    }
    if (address == 0x80e509) {
        unsigned view = cpu->ram[0xb8];
        uint8 object_flag = cpu->ram[0x1009], view_flag = cpu->ram[0xc9 + view];
        if ((object_flag & 0x80) || (view_flag & 0x40)) {
            tmp = *cpu;
            tmp.S++;
            if (guard(&tmp, entry)) fail("unowned object return");
        }
        cpu->ram[0x1009] &= 0x7f;
        cpu->ram[0xc9 + view] &= ~0x40;
        cpu->ram[0x1efc] = 0;
        if (guard(cpu, entry)) fail("full object list");
        cpu->ram[0x1efc] = 2;
        cpu->ram[0xb8] = 1;
        if (guard(cpu, entry)) fail("unaligned view");
        cpu->ram[0xb8] = view;
        cpu->ram[0x1009] = object_flag;
        cpu->ram[0xc9 + view] = view_flag;
    }
    entry.compiled_x = 1;
    if (guard(cpu, entry)) fail("narrow compiled index");
    entry.compiled_x = 0;
    entry.compiled_m = 1;
    if (guard(cpu, entry)) fail("narrow variant");
    return true;
}

#define PROBE(name) \
    extern bool Smk##name##Ready(CpuState *, RecompCompiledEntry); \
    bool Test##name##Ready(CpuState *cpu, RecompCompiledEntry entry) \
    { return probe(cpu, entry, Smk##name##Ready); }
PROBE(Sprite)
PROBE(Project)
PROBE(Clip)
PROBE(ReadProjection)
PROBE(Vector)
PROBE(Surface)
PROBE(Move)
PROBE(Zone)
PROBE(Ground)
PROBE(Select)
PROBE(VramQueue)
PROBE(Unchanged)
PROBE(Palette)
PROBE(Heading)
PROBE(Opponent)
PROBE(Display)
PROBE(ObjectView)
PROBE(Camera)
PROBE(Walk)
PROBE(Handling)
PROBE(Pace)
PROBE(Grid)
PROBE(Scan)
PROBE(Karts)
PROBE(Raster)
PROBE(Timers)
PROBE(Layout)
PROBE(Hide)
PROBE(View)
PROBE(Depth)
PROBE(Pairs)
PROBE(Nearby)
PROBE(TilePlan)
PROBE(TileDma)
PROBE(Icon)
PROBE(Primary)
PROBE(HudTiles)
PROBE(HudDigits)
PROBE(Clock)
PROBE(Perspective)
PROBE(Visible)
PROBE(Shape)

#ifdef SNESRECOMP_REGION_TEST
#include "region_state.h"
#endif

/* Check the indexed sprite handoff before the callee can overwrite
 * registers, scratch bytes or stack data left by the display list. */

int TestIndexed(CpuState *cpu, uint16 s, uint32 site, uint16 base)
{
    if (address == 0x80cca1 && site == 0x80ca37) {
        static uint8 low[0x2000];
        static CpuState before;
        static uint16 entry_stack;
        sprite_calls[enabled]++;
        if (!enabled) {
            entry_stack = s;
            before = *cpu;
            memcpy(low, cpu->ram, sizeof low);
        } else {
            if (s != entry_stack || memcmp(low, cpu->ram, sizeof low))
                fail("WRAM at sprite handoff");
            if (memcmp(cpu, &before, sizeof before)) {
                for (size_t i = 0; i < sizeof before; ++i)
                    if (((uint8 *)&before)[i] != ((uint8 *)cpu)[i])
                        fprintf(stderr, "handoff cpu+%zx  %02x / %02x\n", i, ((uint8 *)&before)[i], ((uint8 *)cpu)[i]);
                fail("CPU at sprite handoff");
            }
        }
    }
    return sr_call_indexed(cpu, s, site, base);
}

static void load(const char *path, void *out, size_t bytes)
{
    FILE *f = fopen(path, "rb");
    if (!f || fread(out, 1, bytes, f) != bytes || fgetc(f) != EOF) fail(path);
    fclose(f);
}

static void put(uint8 *p, unsigned v)
{
    p[0] = v;
    p[1] = v >> 8;
}

static uint32 seed = 7;
static unsigned random16(void)
{
    seed = seed * 1664525u + 1013904223u;
    return seed >> 16;
}

static uint8 initial[kSnesWramSize], reference[kSnesWramSize];
static uint8 state[2][8192];
static size_t saved[2];
static void capture(SaveLoadInfo *info, void *data, size_t bytes)
{
    (void)info;
    if (saved[enabled] + bytes > sizeof state[0]) fail("snapshot overflow");
    memcpy(state[enabled] + saved[enabled], data, bytes);
    saved[enabled] += bytes;
}

/* Use real device waits. Some cases start with a configured projection
 * plane, others use reset state. Exercise both direct and bus reads. */
static void setup_plane(void)
{
    if (trial & 4) {
        const uint16 camera[] = {0, 0, 0x100, 0x80, 0x100, 0, 0x2000};
        cpu_write8(&g_cpu, 0, 0x6000, 2);
        for (int i = 0; i < 7; i++) cpu_write16(&g_cpu, 0, 0x6000, camera[i]);
        for (int i = 0; i < 4; i++) (void)cpu_read16(&g_cpu, 0, 0x6000);
    }
}

static void setup_projection(uint16 xyz[3])
{
    setup_plane();
    if (trial & 8) {
        struct Dsp1 *dsp = sr_dsp1_project06_begin(&g_cpu, 6);
        if (!dsp) fail("projection input not ready");
        sr_dsp1_project06_submit(dsp, xyz[0], xyz[1], xyz[2]);
    } else {
        cpu_write8(&g_cpu, 0, 0x6000, 6);
        for (int i = 0; i < 3; ++i) cpu_write16(&g_cpu, 0, 0x6000, xyz[i]);
    }
}

/* One kart on the rear chain, entered through the original $BB6C.
 * $C9B2 clips the previous projection before $C8B1 reads the next one.
 * Exercise both edges of each unsigned comparison and every ordinary
 * previous frame ($20..$15E, even) with and without mirroring. */
static void setup_rear_kart(unsigned n)
{
    static const struct { uint16 depth, x, y; } visible[] = {
        {0x2ff, 0xfef0, 0xff60}, {0x20, 0x0f, 0x1f}, {0x80, 0xff80, 0xffe0}
    }, clipped[] = {
        {0x300, 0xff80, 0xffe0}, {0x80, 0xfeef, 0xffe0}, {0x80, 0x10, 0xffe0},
        {0x80, 0xff80, 0xff5f}, {0x80, 0xff80, 0x20}
    };
    unsigned slot = (n >> 1) & 7, node = 0x1000 + slot * 0x100;
    unsigned list = n & 1 ? 0xcbf3 : 0xcbff;
    unsigned frame = 0x20 + (n % REAR_FRAMES & ~1u);
    if (n & 1) frame |= 0x8000;
    rear_selector = 0x80c70d;
    bool rear_visible = n < REAR_FRAMES || n >= REAR_FRAMES + REAR_CLIPPED;
    rear_count = rear_visible;
    callback_limit = n >= REAR_FRAMES + REAR_CLIPPED;
    if (callback_limit && n < REAR_GUARDS) {
        /* A live copy of the same descriptor and the special $DBD6
         * animation must both preserve the original $C70D handoff. */
        if (n & 2) {
            memcpy(initial + 0x720, rom + list, 10);
            list = 0x720;
        } else frame = 0;
    }
    put(initial + 0xbe, node);
    uint8 *kart = initial + node;
    memset(kart, 0, 0x100);
    put(kart + 0x0a, 0xb4);
    put(kart + 0x0c, list - 2);
    put(kart + 0x0e, rear_visible ? visible[n % 3].depth : clipped[n % 5].depth);
    put(kart + 0x12, slot * 2);
    put(kart + 0x14, slot << 9);
    put(kart + 0x18, random16() & 1023);
    put(kart + 0x1c, random16() & 1023);
    put(kart + 0x2a, random16());
    put(kart + 0x32, rear_visible ? visible[n % 3].x : clipped[n % 5].x);
    put(kart + 0x34, rear_visible ? visible[n % 3].y : clipped[n % 5].y);
    put(kart + 0xbc, frame);
    if (n < REAR_GUARDS) return;

    /* Vary one condition at a time. At the distance and capacity
     * limits only the selected kart needs the original DSP path. */
    unsigned which = (n - REAR_GUARDS) / 8;
    if (which < 4) {
        bool selected = which & 1, full = which & 2;
        put(initial + 0x38, selected ? slot : (slot ^ 1));
        if (full) put(initial + 0x1efa, 16);
        else put(initial + 0xfba, visible[n % 3].depth - (n & 1));
        put(kart + 0xbc, 0);
        rear_rejected = node;
        rear_count = full ? 16 : 0;
        callback_limit = selected;
        return;
    }
    switch (which) {
    case 4: put(kart + 0x8e, 1); rear_count = 0; break;
    case 5: put(kart + 0x82, 0x80); rear_count = 0; break;
    case 6: put(kart + 0xa0, 4); rear_count = 0; break;
    case 7: put(kart + 0x1f, 0x40); break;
    case 8: put(kart + 0x84, 8); break;
    case 9: put(initial + 0x3c, 0x600); break;
    case 10: put(initial + 0x3c, 0x308); break;
    case 11: put(initial + 0xcc, 0x4fe); break;
    case 12: put(initial + 0xcc, 0x682); break;
    case 13: put(initial + 0xca, 0); break;
    case 14: put(kart + 0xbc, 0x801e); break;
    case 15: /* Lower high-OAM bound and a zero-angle frame at $C61C. */
        put(initial + 0xcc, 0x500);
        put(initial + 0x3c, 0x300);
        put(kart + 0x0e, 0x100);
        memcpy(kart + 0x2a, initial + 0x96, 2);
        callback_limit = 0;
        break;
    case 16: /* A clipped previous frame never reads the icon descriptor. */
        put(kart + 0x0e, 0x300);
        put(kart + 0xbc, 0);
        rear_count = callback_limit = 0;
        break;
    }
}

/* $BBC2 uses the other chain. $E4F9 selects an icon via $E580 and
 * the $DD35 depth ladder. Cross its boundaries in all four slots on
 * ordinary stages and on the $13 palette-override stage. */
static void setup_rear_object(unsigned n)
{
    static const uint16 depths[] = {
        0, 0x1f, 0x20, 0x2f, 0x30, 0x3f, 0x40, 0x4f, 0x50, 0x5f, 0x60, 0x6f,
        0x70, 0x7f, 0x80, 0x9f, 0xa0, 0xbf, 0xc0, 0xdf, 0xe0, 0x2ff, 0x300, 0xff90
    };
    unsigned which = n / 8, node = 0x1840 + (n & 3) * 0x80;
    uint8 *object = initial + node;
    rear_selector = 0x80e509;
    memset(object, 0, 0x80);
    put(initial + 0xc6, node);
    put(initial + 0x124, n & 4 ? 0x13 : 0);
    put(object + 2, 0xc4);
    put(object + 4, 0xe4f7);
    put(object + 0x0e, which < 24 ? depths[which] : 0x80);
    put(object + 0x14, (n & 3) << 9);
    put(object + 0x18, random16() & 1023);
    put(object + 0x1c, random16() & 1023);
    put(object + 0x1f, which & 1 ? 0x40 : 0);
    put(object + 0x32, 0xff80);
    put(object + 0x34, 0xffe0);
    rear_count = which < 22 || which >= 28;
    callback_limit = which >= 28;
    switch (which) {
    case 24: put(object + 0x32, 0xfeef); break;
    case 25: put(object + 0x32, 0x10); break;
    case 26: put(object + 0x34, 0xff5f); break;
    case 27: put(object + 0x34, 0x20); break;
    case 28:
        memcpy(initial + 0x720, rom + 0xe4f9, 16);
        put(object + 4, 0x71e);
        break;
    case 29: put(initial + 0x1efa, 16); rear_count = 16; break;
    case 30: put(initial + 0x3c, 0x308); break;
    case 31: put(initial + 0xcc, 0x682); break;
    case 32: case 33: case 34:
        /* The table at $E5B4 has no flipped coordinate pointers. Only
         * stage $13 overrides the flags before the lookup. Elsewhere
         * use a ROM-backed alternate so the reference avoids DSP IO. */
        put(object + 0x14, (which - 31) << 14);
        put(object + 0x0e, n & 4 ? 0x80 : 0xa0);
        callback_limit = !(n & 4);
        break;
    }
}

/* $CC45 -> $CC89 -> $CC5D draws the player at a fixed depth without
 * reserving a DSP projection. Sweep every $DA62 offset and both mirror
 * states, including $DBD6/$DBDB for the closest views. */
static void setup_rear_player(unsigned n, uint16 angle)
{
    unsigned frame = n & ~1u;
    rear_selector = frame < 0x20 ? 0x80bc86 : frame < 0xa0 ? 0x80bc7e :
                    frame < 0x100 ? 0x80bd5e : frame < 0x120 ? 0x80bc1c : 0x80bd76;
    rear_count = callback_limit = 0;
    put(initial + 0xae, 0xc0);
    put(initial + 0xbe, 0x1000);
    put(initial + 0xcc, n & 4 ? 0x5de : 0x680);
    put(initial + 0x126, 0);
    put(initial + 0xfa0, 0xd1ce);
    put(initial + 0xfba, 0x200);
    put(initial + 0x1110, 0);

    uint8 *kart = initial + 0x1000;
    memset(kart, 0, 0x100);
    put(kart + 0x0a, 0xb4);
    put(kart + 0x0c, 0xcc43);
    put(kart + 0x0e, 0x108);
    put(kart + 0x10, 0x8000);
    put(kart + 0x12, 0x0a);
    put(kart + 0x14, 0x580);
    put(kart + 0x2a, angle - (n & 8 ? 0x144b : 0xc0));
    put(kart + 0x32, 0xff80);
    put(kart + 0x34, 0xffd6);
    put(kart + 0xae, 0x40);
    put(kart + 0xbc, frame | ((n & 1) << 15));
    if (n & 8) {
        put(kart + 0xe2, 4);
        put(kart + 0xe4, 0xc0);
    }
}

/* $F263. Two moving objects share the display list but select different
 * initialization routines and retain the previous depth bin. */
static void setup_rear_item(unsigned n)
{
    unsigned node = n & 1 ? 0x1a80 : 0x1a00;
    uint8 *item = initial + node;
    unsigned which = n / 8;
    memset(item, 0, 0x80);
    rear_selector = 0x80ccd2;
    put(initial + 0xbe, node);
    put(item + 0x0a, 0xb4);
    put(item + 0x0c, 0xf261);
    put(item + 0x0e, which == 11 ? 0x480 : 0x1f + (which * 16));
    put(item + 0x14, n & 3);
    put(item + 0x18, random16() & 1023);
    put(item + 0x1c, random16() & 1023);
    put(item + 0x1f, (n & 3) << 6);
    put(item + 0x32, which == 12 ? 0x11 : 0xff80);
    put(item + 0x34, 0xffe0);
    put(item + 0x36, n & 2 ? 0x140 : 0);
    unsigned owner = 0x1000 + ((n & 7) << 8);
    put(item + 0x6a, owner);
    put(initial + owner + 0x12, 2 * (n & 7));
    put(item + 0x70, (unsigned[]){0, 8, 10, 12}[(n >> 1) & 3]);
    put(item + 0x76, 2 * (which % 11));
    rear_count = which != 11 && which != 12;
    callback_limit = which >= 13;
    if (which == 13) put(item + 0x6c, 1);
    if (which == 14) put(item + 0x70, 6);
    if (which == 15) {
        memcpy(initial + 0x720, rom + 0xf263, 6);
        put(item + 0xc, 0x71e);
    }
}

static void setup_item_or_rear_walk(void)
{
    unsigned n = trial - WALK_CASES;
    callback_count[0] = callback_count[1] = 0;
    rear_rejected = 0;
    g_cpu.S = (trial & 2 ? 0x1fee : 0x1fe) + (trial & 1);
    uint16 angle = random16();
    put(initial + 0x38, 7);
    put(initial + 0x3c, 0x200 + 16 * (n % 64));
    put(initial + 0x94, angle);
    put(initial + 0x96, angle ^ 0x8000);
    put(initial + 0x9a, 0x90);
    put(initial + 0xa6, 2);
    put(initial + 0xaa, 0x1000);
    put(initial + 0xb8, 2);
    put(initial + 0xbe, 0xb4);
    put(initial + 0xc6, 0xc4);
    put(initial + 0xca, 0x8000);
    put(initial + 0xcc, n & 4 ? 0x620 : 0x680);
    put(initial + 0xfba, 0xffff);
    put(initial + 0xfbe, 1);
    put(initial + 0x1e94, 0x8000);
    put(initial + 0x1e98, 0);
    put(initial + 0x1efa, 0);
    put(initial + 0x1efc, 16);
    if (address == 0x80bae9) {
        unsigned node = n & 1 ? 0x1a00 : 0x1a80;
        uint8 *item = initial + node;
        memset(item, 0, 0x80);
        put(initial + 0xb2, node);
        put(initial + 0xc2, 0xc0);
        put(initial + 0xb8, 0);
        put(initial + 0xc8, 0);
        put(initial + 0xcc, 0x3e0);
        put(initial + 0x98, n & 16 ? 0x20 : 0x4000);
        put(initial + 0x1e96, 0);
        put(initial + 0x1ef8, 0);
        put(item + 2, 0xb0);
        put(item + 4, 0xf243);
        put(item + 0x14, n & 7);
        put(item + 0x18, n & 15);
        put(item + 0x1c, n & 31);
        put(item + 0x1f, n & 4 ? 0x80 : 0);
        put(item + 0x30, n & 8 ? 0x140 : 0);
        put(item + 0x5a, n & 32 ? 0x4000 : 0);
        put(item + 0x74, n % 11 * 2);
        memset(initial + 0xb00, 0, 0x100);
        rear_selector = 0x80ccd2;
        rear_count = 0;
        callback_limit = n >= 160;
        if (n >= 176) put(item + 0x6c, 1);
        else if (n >= 160) put(initial + 0x3c, 0x208);
        return;
    }
    if (n < REAR_OBJECTS) setup_rear_kart(n);
    else if (n < REAR_PLAYERS) setup_rear_object(n - REAR_OBJECTS);
    else if (n < REAR_ITEMS) setup_rear_player(n - REAR_PLAYERS, angle);
    else if (n < REAR_MIXED) setup_rear_item(n - REAR_ITEMS);
    else {
        /* First a visible kart or one rejected by the screen bounds,
         * then a mutable object list. Compare CPU and WRAM on entry to
         * the second callback, before any later PLB/RTL can mask errors. */
        unsigned i = n - REAR_MIXED;
        setup_rear_kart(i & 64 ? REAR_FRAMES + i % 80 : i);
        put(initial + 0x3c, 0x300);
        setup_rear_object(28 * 8 + (i & 7));
        put(initial + 0x1840 + (i & 3) * 0x80 + 0x0e, 0);
        rear_count = i & 64 ? 1 : 2;
    }
}

extern bool SmkRasterInterrupt(CpuState *, uint32, uint32);

/* Reproduce the normal adapter's IRQ entry and return around the
 * compiled vector. Compare the full interrupt with the direct path. */
static void test_vector(uint32 pc)
{
    if (enabled) {
        g_sr_runner_event_mask = SR_EVENT_MASK_INTERRUPT;
        if (SmkRasterInterrupt(&g_cpu, 0xff8a, pc)) fail("observed IRQ");
        g_sr_runner_event_mask = 0;
        if (SmkRasterInterrupt(&g_cpu, 0xff85, pc)) fail("wrong IRQ vector");
        if (!SmkRasterInterrupt(&g_cpu, 0xff8a, pc)) fail("IRQ vector declined");
        return;
    }
    cpu_mirrors_to_p(&g_cpu);
    CpuState saved = g_cpu;
    cpu_push_interrupt_frame(&g_cpu);
    cpu_write16(&g_cpu, 0, g_cpu.S + 2, pc);
    g_cpu.PB = 0;
    g_cpu.host_return_valid = 0;
    g_cpu.P = (g_cpu.P | CPU_P_I) & ~CPU_P_D;
    cpu_p_to_mirrors(&g_cpu);
    if (cpu_dispatch_pc_from(&g_cpu, 0xff8a, saved.S, pc) != RECOMP_RETURN_NORMAL)
        fail("IRQ did not return");
    g_cpu.PB = saved.PB;
    g_cpu.host_return_valid = saved.host_return_valid;
    cpu_mirrors_to_p(&g_cpu);
}

static void run(const DispatchEntry *row)
{
    bool raster = address == 0x80801f;
    bool long_video = address == 0x81ba4a || address == 0x81fa61;
    bool check_video = raster || long_video || address == 0x80f68d ||
                       address == 0x808abb || address == 0x81bac9;
    SrRowCallSite site = {row, (address & 0xff0000) | 0x8000 | ((is_walk() || raster || long_video) ? SR_CALL_SITE_LONG : 0)};
    for (size_t i = 0; i < sizeof initial; i++) initial[i] = random16();
    cpu_state_init(&g_cpu, g_ram);
    g_cpu.emulation = 0;
    g_cpu.PB = 0x80;
    g_cpu.DB = trial & 1 ? 0 : 0x80;
    g_cpu.P = random16() & 0xc7;
    cpu_p_to_mirrors(&g_cpu);
    if (trial & 2) g_cpu.P ^= 0xc3;
    g_cpu.S = 0x1ff;
    g_cpu.A = random16();
    g_cpu.Y = random16();
    g_cpu.X = address == 0x80af8f || address == 0x80879a || address == 0x80890d || address == 0x80a4d0 || address == 0x80fa5a ? 0x1000 : 0x62;
    put(initial + 0x64, 0xc055); /* JMP through WRAM to a real bank $80 RTS */
    if (address == 0x80c7ba || address == 0x80c7f2) {
        /* Live JMP chains through activation-preserving tails, including
         * partially supported lists and the ROM's secondary sprite list. */
        switch (trial % 5) {
        case 1:
            put(initial + 0x64, 0xccf1);
            put(initial + 0x66, 0xc055);
            break;
        case 2:
            put(initial + 0x64, 0xc836);
            put(initial + 0x66, 0xc055);
            break;
        case 3:
            put(initial + 0x64, 0xccf1);
            put(initial + 0x66, 0xc128);
            put(initial + 0x68, 0xca64);
            break;
        case 4:
            g_cpu.X = 0xcc1f;
            break;
        }
    }
    put(initial + 0xb4, 0x1000);
    put(initial + 0x3c, 0x300);
    uint8 *obj = initial + 0x1000;
    if (address == 0x80b1be) {
        static const uint16 modes[] = {4, 10, 0x14, 0x1a, 0x40, 0x42, 0x7fff, 0x8000, 0xffff};
        g_cpu.X = 0x1000 + ((trial & 7) << 8);
        uint8 *kart = initial + g_cpu.X;
        put(kart + 0x10, random16() & ~0x1000);
        put(kart + 0xa0, 0);
        put(kart + 0xc4, (random16() & ~0xc) | (trial & 8 ? 0x18 : 0x24));
        put(kart + 0xae, modes[trial % 9]);
        put(kart + 0xe0, random16() & ~0xe081);
        put(kart + 0xe2, random16() & ~0x1a00);
    }
    if (item_or_rear_walk()) {
        setup_item_or_rear_walk();
    } else if (is_walk()) {
        /* Enter through PHB/PHK/PLB and finish through the real PLB/RTL.
         * The two lists overlap in depth, with ties and single-chain tails. */
        bool second = address == 0x80bb7e;
        bool map_objects = second && (trial & 256) && (trial & 128);
        unsigned left = second ? 0xb4 : 0xb0;
        unsigned off = second ? 10 : 2;
        unsigned depth = second ? 14 : 6;
        unsigned na = trial % 5, nb = (trial / 5) % 5;
        if (!second && (trial & 256) && nb == 4) nb = 3;
        if (!na && !nb) na++;
        g_cpu.S = (trial & 2 ? 0x1fee : 0x1fe) + (trial & 1);
        put(initial + 0xb8, second ? 2 : 0);
        put(initial + 0x1e96 + (second ? 2 : 0), 0);
        put(initial + 0xfbe, 1); /* normal immediate return from $EC30 */
        put(initial + 0xc8, 0x4000);
        put(initial + 0xca, map_objects ? 0xc000 : 0x4000);
        if (!second && (trial & 256)) {
            put(initial + 0xc8, 0);
            put(initial + 0x1ef8, 0);
            put(initial + 0x1efc, 16);
            put(initial + 0x38, 7);
            put(initial + 0xfba, trial & 128 ? 0xffff : 0);
            put(initial + 0x98, 0x4000);
        }
        for (unsigned side = 0; side < 2; ++side) {
            unsigned sentinel = left + side * 16;
            unsigned prev = sentinel, link = side ? 2 : off;
            unsigned length = side ? nb : na;
            for (unsigned i = 0; i < length; ++i) {
                unsigned node = 0x1000 + (4 * side + i) * 0x100;
                if (map_objects && side) {
                    /* A non-hidden $E4F9 object still takes the map's
                     * immediate return at $E509 without dispatch. */
                    node = 0x1840 + i * 0x80;
                    initial[node + 9] &= 0x7f;
                }
                put(initial + prev + link, node);
                put(initial + node + depth, trial % 4 ? random16() : 0x8000);
                if (!second && (trial & 256)) {
                    put(initial + node + 6, (trial * 21 + i * 127) & 0x7fff);
                    put(initial + node + 0x20, 4);
                    put(initial + node + 0x5a, i & 1 ? 0x4000 : 0);
                    put(initial + node + 4, side ? 0xcbb9 : i & 1 ? 0xcb7b : 0xcb87);
                } else if (second && (trial & 256)) {
                    unsigned object_list = map_objects ? 0xe4f7 : 0xe4e7;
                    put(initial + node + link + 2, side ? object_list : i & 1 ? 0xcbf1 : 0xcbfd);
                } else put(initial + node + link + 2, link == 10 ? 0x61e : 0x5fe);
                prev = node;
            }
            put(initial + prev + link, sentinel);
        }
        put(initial + 0x600, 0xc730);
        put(initial + 0x620, 0xc70d);
        put(initial + 0x608, 0x680);
        put(initial + 0x628, 0x680);
        put(initial + 0x680, 0xc055);
        callback_count[0] = callback_count[1] = 0;
        callback_limit = (trial & 256) ? 0 : na + nb;
    }
    if (address == 0x80861a || address == 0x808621) {
        unsigned view = address == 0x808621 ? 2 : 0;
        g_cpu.S = (trial & 2 ? 0x1fee : 0x1fc) + (trial & 1);
        static const uint16 mode[] = {0, 0, 0, 0, 2, 4, 6, 8};
        put(initial + 0xa4 + view, mode[trial % 8]);
        put(initial + 0xa8 + view, 0x1000);
        put(initial + 0xac + view, ((trial & 3) << 13) | ((trial >> 3 & 1) << 15));
        if (trial & 16) put(obj + 0xa6, 0);
        if (trial & 32) {
            put(initial + 0x7c + view, 0x20);
            put(initial + 0x84 + view, 0x100);
            put(initial + 0x80 + view, 0x2000);
        }
    }
    if (address == 0x80c128) {
        put(obj + 0xbc, (trial & 31) * 17 + ((trial & 32) << 10));
        put(obj + 0x32, trial & 2 ? 0xff00 | (trial & 255) : random16());
        put(initial + 0x1ee4, trial & 4);
        put(obj + 0x82, trial & 8);
        put(obj + 0x84, trial & 16);
    }
    if (address == 0x80879a) {
        put(obj + 0x10, trial & 1 ? 0x8000 : 0);
        put(obj + 0xa0, 0);
        if (trial < 16) {
            put(obj + 0x16, trial & 1 ? 0xffff : 0);
            put(obj + 0x1a, trial & 2 ? 0xffff : 0);
            put(obj + 0x1c, trial & 4 ? 0x7fff : 0x8000);
            put(obj + 0x24, trial & 8 ? 0x8001 : 0x7fff);
        }
        put(initial + 0x1094, 0x1100);
        put(initial + 0x1194, 0x1200);
    }
    if (address == 0x80890d) {
        unsigned x = random16() & 0x3ff, y = random16() & 0x3ff;
        put(initial + 0xa, x);
        put(initial + 0xc, y);
        obj[0xe3] &= 0x7f;
        obj[0xdc] = initial[0x15000 + (y >> 4) * 64 + (x >> 4)] = trial % 127;
    }
    if (address == 0x80af8f) {
        static const uint16 delta[] = {0, 1, 0x1ff, 0x200, 0x7ff, 0x800, 0x7fff, 0x8000,
                                       0xf7ff, 0xf800, 0xfdff, 0xfe00, 0xfffe, 0xffff};
        uint16 turn = trial < 112 ? delta[(trial / 2) % 14] : random16();
        uint16 angle = random16();
        put(obj + 0xe2, random16() & ~0xa00);
        put(obj + 0xc8, random16() & 255);
        put(obj + 0xa2, angle);
        put(obj + 0x2a, trial & 1 ? angle + turn : angle);
        put(obj + 0xfa, angle + turn);
    }
    if (address == 0x80cca1) {
        g_cpu.S = (trial & 2 ? 0x1fee : 0x1fe) + ((trial >> 3) & 1);
        static const uint16 modes[] = {0, 4, 0x40, 0x42, 0x46, 0x4c, 0x50, 0x52};
        g_cpu.X = 0xcc29;
        /* The callback indexes high OAM relative to $CC. Random data
         * here can route an original sprite write into the APU ports. */
        put(initial + 0xcc, 0x3e0);
        put(initial + 0xb8, 0);
        put(initial + 0xac, 0x8000);
        put(initial + 0x1e96, 0);
        put(initial + 0x1e92, 0);
        put(initial + 0xfc0, 0);
        const uint16 items[] = {0, 0xa003, 0xc004, 0x8003};
        put(initial + 0xd70, items[(trial >> 3) & 3]);
        put(initial + 0xd78, trial & 8 && !(trial & 16) ? 7 : 0);
        initial[0x28] &= 0x7f;
        put(initial + 0x1f06, 0);
        put(initial + 0x126, (trial >> 3) % 2);
        put(initial + 0x2c, trial % 7 == 1 ? 6 : 2);
        put(initial + 0x38, trial);
        put(initial + 0xc8, 0x1000);
        memset(obj, 0, 256);
        put(obj, trial & 2 ? 0x1a80 : 0xb0);
        put(obj + 2, trial & 4 ? 0x1200 : 0xb0);
        /* Hit both sides of the unsigned neighbor tests, including
         * the carry from CPY and wraparound at the vertical boundary. */
        static const uint16 near_x[] = {0xfeff, 0xff00, 0xff7f, 0xff80};
        static const uint16 near_y[] = {0xff3e, 0xff3f, 0xff9e, 0xff9f};
        put(initial + 0x1aac, near_x[(trial >> 3) & 3]);
        put(initial + 0x1aae, near_y[(trial >> 5) & 3]);
        put(initial + 0x1212, 0);
        put(initial + 0x122c, near_x[(trial >> 4) & 3]);
        put(initial + 0x1230, trial & 16 ? 0x8000 : 0);
        put(initial + 0x1288, 0);
        put(obj + 0x10, 0x8001);
        put(obj + 0x14, random16());
        put(obj + 0x18, random16() & 1023);
        put(obj + 0x1c, (random16() & 1023) + 1);
        put(obj + 0x2a, random16());
        put(obj + 0x4e, random16());
        put(obj + 0x5a, (trial & 1) ? 0x4000 : 0);
        put(obj + 0x62, trial & 16 ? trial % 10 : 0);
        static const uint16 timers[] = {0, 1, 0x40, 0x8000};
        put(obj + 0x82, trial & 1 ? 3 : 0);
        /* Keep artificial event combinations on the blink path so
         * the sprite callback never interprets arbitrary effect data. */
        put(obj + 0x84, trial & 1 ? timers[(trial >> 5) & 3] : 0);
        put(obj + 0x60, (trial & 65) == 65 ? 0x8000 : 0);
        put(obj + 0xe4, (trial >> 1) & 0x1ff);
        put(obj + 0xac, trial & 8 ? 0x10 : 0);
        put(obj + 0x9e, trial % 15 - 7);
        put(obj + 0xae, modes[trial % 8]);
        put(obj + 0xba, (trial % 16)*2 | (trial & 64 ? 0x8000 : 0) |
                        ((trial & 33) == 33 ? 0x160 : 0));
        put(obj + 0xe2, random16() & ~0x28);
        put(obj + 0xea, trial % 11 ? random16() : 0);
        for (int i = 0; i < 256; ++i) initial[0xb00 + i] &= 0x7f;
    }
    if (address == 0x80877b) {
        g_cpu.S = (trial & 2 ? 0x1fee : 0x1fe) + ((trial >> 3) & 1);
        put(initial + 0xe8e, 0);
        put(initial + 0x1094, 0x1300);
        put(initial + 0x1194, 0x1600);
        for (unsigned i = 0; i < 8; ++i) {
            obj = initial + 0x1000 + i * 256;
            put(obj + 0x10, trial & (1 << i) ? 4 : 0);
            put(obj + 0x18, i * 32 + 16);
            put(obj + 0x1c, 0x20);
            put(obj + 0x22, random16() % 1024 - 512);
            put(obj + 0x24, random16() % 1024 - 512);
            put(obj + 0x2e, 0);
            put(obj + 0x34, 0xffff);
            put(obj + 0xa0, 0);
            put(obj + 0xdc, (trial & 0x100) && !(i & 1) ? 3 : 2);
            put(obj + 0xe2, random16() & 0x7fff);
            put(obj + 0xe6, 0);
            put(obj + 0xea, 0x100);
        }
        memset(initial + 0x15000, 2, 4096);
    }
    if (address == 0x80ad5e) {
        g_cpu.S = (trial & 2 ? 0x1fee : 0x1fe) + ((trial >> 3) & 1);
        g_cpu.X = 0x1000 + (trial % 8) * 256;
        obj = initial + g_cpu.X;
        put(obj + 0x10, (random16() & ~3) | 4);
        put(obj + 0xac, 0);
        put(obj + 0xc8, random16() & 255);
        put(obj + 0xda, trial % 4 * 2);
        put(obj + 0xe6, trial % 7 * 2);
        if (trial & 8) put(obj + 0xea, trial % 16 * 64);
    }
    if (address == 0x80a2a3) {
        g_cpu.S = (trial & 2 ? 0x1fee : 0x1fe) + ((trial >> 3) & 1);
        put(initial + 0x38, 0);
        put(initial + 0x2c, 2);
        put(initial + 0x17e, trial & 4 ? random16() : 0);
        for (unsigned k = 0; k < 8; ++k) {
            obj = initial + 0x1700 - k * 256;
            put(obj + 0x10, k <= trial % 6 ? 4 : 0);
            put(obj + 0x12, k * 2);
            put(obj + 0xa0, 0);
            put(obj + 0xac, 0);
            put(obj + 0xae, trial & 8 ? 0x40 : 4);
            put(obj + 0xc4, random16() & ~0xc);
            put(obj + 0xc6, (trial + k) % 4);
            put(obj + 0xc8, random16() & 255);
            put(obj + 0xda, 0);
            put(obj + 0xe6, 0);
            put(obj + 0xe0, random16() & ~0xe081);
            put(obj + 0xe2, random16() & ~0x1a00);
            /* First or middle kart can need generated steering.
             * Exercise both transitions within the same grid. */
            if ((trial & 64) && k == ((trial >> 7) & 1)) {
                put(obj + 0xe2, 0x200);
                put(obj + 0xe4, 0x200);
            }
        }
    }
    if (address == 0x808e60 || address == 0x808e91) {
        bool other = address == 0x808e91;
        static const uint16 queue[] = {0, 6, 12, 24, 30, 36, 42, 72, 78, 84, 90};
        put(initial + 0x4a, queue[trial % 11]);
        put(initial + 0x38, trial % 5);
        put(initial + 0x2c, trial & 32 ? 0 : 1);
        put(initial + 0x12e, 0);
        put(initial + 0x144, 0);
        put(initial + (other ? 0xe4e : 0xe4c), trial % 8);
        for (unsigned k = 0; k < 8; ++k) {
            uint8 *kart = initial + 0x1000 + 256 * k;
            put(kart + 0x10, (trial + k) % 3 ? 4 : 0);
            put(kart + 0x12, 4);
            put(kart + (other ? 0x36 : 0x30), k * 2);
            put(kart + (other ? 0xbc : 0xba), (trial & 8) && (k == trial % 7) ? 0xffff : k * 2);
        }
    }
    if (address == 0x80ad48) {
        g_cpu.S = (trial & 2 ? 0x1fee : 0x1fe) + ((trial >> 3) & 1);
        static const uint16 modes[] = {4, 10, 0x40, 0x42, 0x5a, 0x7c, 0x8000, 0xffff};
        static const uint16 counts[] = {0, 1, 2, 0xffff, 0xfffe, 0x8000, 0x7fff};
        g_cpu.X = 0x1000 + (trial % 8) * 256;
        obj = initial + g_cpu.X;
        put(initial + 0x17e, trial % 5 == 3 ? random16() : 0);
        put(initial + 0x2c, 2);
        put(obj + 0x10, (random16() & 0xfff) | 1);
        put(obj + 0x12, (trial % 8) * 2);
        put(obj + 0xa0, 0);
        put(obj + 0xae, modes[trial % 8]);
        put(obj + 0xc4, (random16() & ~0xc) | (trial & 2 ? 0x24 : 0));
        put(obj + 0xc6, counts[trial % 7]);
        put(obj + 0xc8, random16() & 255);
        put(obj + 0xe0, random16() & ~0xe081);
        put(obj + 0xe2, random16() & ~0x1a00);
        if (trial & 1) memcpy(obj + 0x2a, obj + 0xa2, 2);
    }
    if (address == 0x8083c9) {
        put(initial + 0xe8a, trial % 6 == 0 ? random16() : 0);
        put(initial + 0x126, trial % 6 == 1 ? 9 : 10);
        put(initial + 0x17e, trial % 6 == 2 ? 1 : 0);
        initial[0x38] = trial % 6 == 3 ? 7 : random16();
    }
    if (address == 0x808f82 || address == 0x808eed) {
        g_cpu.A = trial % 8;
        uint8 *kart = initial + 0x1000 + 256 * g_cpu.A;
        put(kart + 0x10, trial % 3 ? 1 : 0);
        if (address == 0x808eed) memcpy(kart + 0x30, kart + 0xba, 2);
        else memcpy(kart + 0x36, kart + 0xbc, 2);
        put(initial + 0x1e, trial % 7 ? random16() : 0xffff);
    }
    if (address == 0x80c730 || address == 0x80c70d) {
        bool other = address == 0x80c70d;
        put(initial + (other ? 0xca : 0xc8), (trial % 4 == 0) << 14);
        put(initial + 0xfba, 10);
        put(obj + (other ? 14 : 6), trial % 4 == 1 ? 9 : 10);
        put(initial + (other ? 0x1efa : 0x1ef8), trial & 8 ? 2 : 1);
        put(initial + 0x1efc, 2);
        initial[0x38] = trial % 4 == 2 ? 0 : 1;
        for (int i = 0; i < 4; ++i) {
            put(initial + 0x64 + 2*i, 0x300 + 16*i);
            put(initial + 0x300 + 16*i, trial & 4 ? 0xc7f2 : trial & 16 ? 0xc6e3 : 0xc055);
            put(initial + 0x302 + 16*i, 0xc055);
        }
    }
    if (address == 0x80e509) {
        unsigned view = trial & 2;
        put(initial + 0xb8, view);
        put(initial + 0xc8 + view, random16() & ~0x4000);
        put(initial + 0x1ef8 + view, 1);
        put(initial + 0x1efc, 2);
        static const uint16 stages[] = {0, 0x13, 0x12, 0x14, 0x8000, 0x400};
        put(initial + 0x124, stages[(trial >> 5) % 6]);
        put(obj + 8, random16() & 0x7fff);
        if (trial % 8 == 1) obj[9] |= 0x80;
        if (trial % 8 == 2) initial[0xc9 + view] |= 0x40;
        /* Include a live list with an unknown tail at each boundary. */
        const uint16 route[] = {0xc7f2, 0xe4d0, 0xc2fc, 0xc836};
        unsigned count = (trial >> 2) % 6;
        if (count > 4) count = 4;
        for (unsigned i = 0; i < count; i++) put(initial + 0x64 + i*2, route[i]);
        put(initial + 0x64 + count*2, 0xc055);
    }
    if (address == 0x80c730 && (trial & 32)) {
        put(obj + 0x5a, trial & 8 ? 0x4000 : 0);
        put(obj + 0x20, 0);
        put(obj + 0x18, trial % 1024);
        put(obj + 0x1c, 64);
        for (int i = 0; i < 256; ++i) initial[0xb00 + i] &= 0x7f;
        /* Exercise both a terrain-only list and a projected list. The
         * selected kart runs the original effect timers at $EB29. */
        for (int i = 0; i < 4; i++) {
            uint8 *list = initial + 0x300 + 16*i;
            bool project = (trial & 4) && (trial % 4 != 2);
            if (project) {
                put(list, 0xc7ba);
                list += 2;
            }
            put(list, 0xf930);
            put(list + 2, 0xeb29);
            if (project) {
                put(list + 4, 0xccf1);
                put(list + 6, 0xc836);
                put(list + 8, 0xc055);
            } else put(list + 4, 0xc6e3);
        }
    }
    if (address == 0x80fa5a || address == 0x80f930) {
        put(obj + 0x5a, trial & 1 ? 0xc000 : 0);
        put(obj + 0x20, trial % 10 == 0 ? 4 : 0);
        unsigned y = trial % 7 ? random16() % 1024 + 1 : 0;
        unsigned x = trial % 11 ? random16() % 1024 : 1024;
        put(obj + 0x1c, y);
        put(obj + 0x18, x);
        for (int i = 0; i < 256; ++i) initial[0xb00 + i] &= 0x7f;
    }
    if (address == 0x80c836) {
        put(initial + 0x98, trial % 4 ? 0x40 : random16());
        put(initial + 0x1ef8, trial % 3);
        put(initial + 0x1efc, 2);
    }
    if (address == 0x808e01) {
        /* Transfers overlap at some destinations. The last descriptor
         * in memory must execute first, including when lengths are odd. */
        initial[0x4a] = (trial % 12) * 6;
        for (unsigned i = 6; i <= initial[0x4a]; i += 6) {
            uint8 *q = initial + 0xe9a + i;
            put(q, (i % 5) * 4);
            put(q + 2, 0x8000 + i * 16);
            q[4] = 0x7e;
            q[5] = 1 + (random16() % 128);
        }
    }
    if (address == 0x80f64e || address == 0x80f68d) {
        put(initial + 0xdfc, trial % 7 == 0);
        put(initial + 0xdf8, 2 * (trial % 4));
        for (unsigned k = 0; k < 8; k += 2) {
            unsigned offset = 0xf62e + 4 * k + ((initial[0x38] & 3) << 1);
            unsigned ptr = rom[offset] | rom[offset + 1] << 8;
            put(initial + ptr + 4, random16() % 0x100);
            if ((trial + k) & 4) put(initial + ptr + 8, 0);
            put(initial + 0xde8 + k, (trial + k) % 3 ? random16() : 0);
            put(initial + 0xde0 + k, 1 + random16() % 255);
            put(initial + 0xdf0 + k, trial & 8 ? 0x6000 : random16());
        }
    }
    if (raster) {
        static const uint8 phases[] = {2, 4, 8, 10};
        initial[0xd0] = phases[trial % 4];
        initial[0xfda] = trial & 4 ? random16() : 0;
        initial[0xa6] = trial & 8 ? 2 : 0;
        put(initial + 0xe8a, trial & 16);
        put(initial + 0x126, 10);
        put(initial + 0x17e, trial & 32);
        g_cpu.S = (trial & 64 ? 0x1ff : 0x1ff0) - ((trial >> 7) & 1);
    }
    if (address == 0x80f8f8) {
        unsigned count = trial % 9;
        for (unsigned i = 0; i <= count; ++i) {
            unsigned x = i == count ? 0 : 0x1000 + i * 0x100;
            put(initial + 0x10e + i * 2, x);
            if ((trial + i) & 1) put(initial + x + 0x5a, 0);
            if ((trial + i) & 2) put(initial + x + 0x5e, 0);
            if ((trial + i) & 4) put(initial + x + 0x5c, 0);
        }
    }
    if (address >> 16 == 0x81) {
        g_cpu.PB = g_cpu.DB = 0x81;
        g_cpu.S = trial & 1 ? 0x1ff1 : 0x1ff;
        unsigned view = (trial >> 1) & 2, base = view ? 0x420 : 0x200;
        put(initial + 0xb8, view);
        put(initial + 0xce, base);
        put(initial + 0xcc, view ? 0x5de : 0x3e0);
        put(initial + 0x3c, base + 16 * (trial % 30));
        put(initial + 0x1ef0 + view, trial % 5 ? base + 16 * (random16() % 32) : 0);
        if (address == 0x8182e8 || address == 0x818328 || address == 0x8182e1 || address == 0x8182cf) {
            bool other = address == 0x818328;
            unsigned head = other ? 0xb4 : address == 0x8182e1 ? 0xc0 : address == 0x8182cf ? 0xc4 : 0xb0;
            unsigned offset = other ? 8 : 0;
            bool alt = trial & 16;
            initial[other ? 0xcb : 0xc9] = alt ? 0x40 : 0;
            unsigned depth = other ? (alt ? 0x34 : 14) : head == 0xc4 ? 14 : head == 0xb0 && alt ? 0x2e : 6;
            unsigned n = trial % 9, prev = head;
            for (unsigned k = 0; k <= n; ++k) {
                unsigned x = k == n ? head : 0x1000 + k * 0x100;
                put(initial + prev + offset + 2, x);
                put(initial + x + offset, prev);
                if (x != head) put(initial + x + depth, trial & 32 ? random16() : 80 - k / 2);
                prev = x;
            }
        }
    }
    if (address == 0x819751 || address == 0x8196e3) {
        unsigned n = trial % 9;
        unsigned prev = 0xb0;
        put(initial + 0x1018, 0);
        put(initial + 0x101c, 0);
        put(initial + 0xd28, trial % 13);
        put(initial + 0x1f14, trial & 8 ? 0x20 : random16());
        for (unsigned k = 0; k < n; ++k) {
            unsigned y = 0x1100 + 256 * k;
            put(initial + prev + 2, y);
            put(initial + 0x1da0 + 2 * k, y);
            put(initial + y + 6, trial & 16 ? 0x100 : random16());
            put(initial + y + 0x18, trial & 32 ? 0 : random16());
            put(initial + y + 0x1c, (k + 1) * (trial & 64 ? 0x7ffc : 4));
            prev = y;
        }
        put(initial + prev + 2, 0xb0);
        put(initial + 0x1da0 + n * 2, 0);
    }
    if (address >= 0x80bc1c && address <= 0x80bd76) {
        g_cpu.X = 0x1200 + (trial & 1);
        put(initial + 0x3c, 0x200 + 16 * (trial % 64));
        put(initial + 0xcc, trial & 2 ? 0x600 : 0x601);
        put(initial + g_cpu.X + 2, 0x1500);
        put(initial + g_cpu.X + 4, 0x1700 + (trial & 1));
        put(initial + g_cpu.X + 8, 0x1601);
        put(initial + g_cpu.X + 10, 0x1800);
    }
    if (address == 0x808abb) {
        initial[0x172] = trial & 1 ? 2 : 5;
        initial[0xa4] = trial & 2 ? 2 : 0;
        initial[0xfd8] = trial & 4 ? random16() : 0;
        initial[0x17a] = trial & 8 ? random16() : 0;
    }
    if (long_video) {
        g_cpu.DB = trial & 8 ? 0x81 : 0x80;
        put(initial + 0xa4, trial & 6);
        put(initial + 0xa6, (trial >> 2) & 6);
        initial[0x95] = trial;
        initial[0x97] = 255 - trial;
        put(initial + 0xd00, 0x800);
        put(initial + 0xd02, 0x900);
        initial[0xd04] = trial & 1 ? 0 : 0x7e;
        initial[0xd06] = trial & 2 ? 0x7f : 0;
    }
    if (address == 0x81bac9) {
        unsigned y = initial[0xb8];
        initial[0xe00 + y] = trial % 100;
        put(initial + 0x154 + y, trial % 11);
    }
    if (address == 0x81b964) {
        put(initial + 0xc8, 0x1000);
        put(initial + 0xd56, 0);
        put(initial + 0xf86, 0xf35 + trial % 8);
    }
    if (address == 0x80c91c || address == 0x80cd1c || address == 0x80c2e5 ||
        address == 0x80ccd2 || address == 0x80c309 || address == 0x80c3c4 || address == 0x80c45e) {
        g_cpu.X = 0x1300 + (trial & 1);
        unsigned list = g_cpu.X;
        put(initial + 0xb8, trial & 2);
        put(initial + 0x18, trial % 11);
        put(initial + 0x1a, random16());
        put(obj + 0x1f, 0);
        put(obj + 0x82, 0);
        put(obj + 0x8e, 0);
        put(obj + 0xa0, trial & 0xfe);
        put(initial + 0x1a00, 0xc055);
        if (address == 0x80c91c || address == 0x80cd1c) {
            put(initial + list + 2, 0xc055);
        } else if (address == 0x80c2e5 || address == 0x80ccd2) {
            put(initial + list + 2, 0x1a00);
            put(initial + list + 4, 0x1a00);
        } else {
            for (unsigned i = 0; i <= 10; ++i) {
                put(initial + 0x1601 + i * 2, 10 - i);
                put(initial + list + 4 + i * 2, 0x1a00);
            }
            if (address == 0x80c309) put(initial + list + 2, 0x1601);
            else {
                put(initial + list + 2, 0x1700);
                put(initial + list + 4, 0x1601);
                put(initial + 0x94, 0x5678);
                put(obj + 0x2a, trial & 32 ? 0x5678 : random16());
                put(obj + 0x84, (trial & 4) || address == 0x80c45e ? (trial & 8 ? 8 : 0x180) : 0);
                put(obj + 0x8e, trial & 16);
                put(obj + 0x6c, 0);
                put(obj + 0xba, ((trial & 16) << 11) | (trial & 254));
                put(initial + 0x1700 + (trial & 254), 0x1a00);
            }
        }
    }
    uint16 xyz[] = {random16(), random16(), random16()};
    if (trial & 16) for (int i = 0; i < 3; i++) xyz[i] = (xyz[i] & 1023) - 512;
    if (!is_walk()) {
        callback_count[0] = callback_count[1] = 0;
        callback_limit = sizeof callbacks / sizeof callbacks[0];
    }
    sprite_calls[0] = sprite_calls[1] = 0;
    CpuState original = g_cpu, expected;
    uint32 block = 0;
    uint64_t cycles = 0;
#ifdef SNESRECOMP_REGION_TEST
    DispatchEntry test_row = *row;
    test_row.variant[0] = oracle;
    for (pass = 0; pass < region_passes; ++pass) {
        enabled = pass != 0;
        site.route = pass == 2 ? &test_row : row;
#else
    for (enabled = 0; enabled <= 1; ++enabled) {
#endif
        memcpy(g_ram, initial, sizeof initial);
        g_cpu = original;
        visits = allowed = 0;
        if (check_video) {
            g_ppu->surfaceBindingGeneration = 0;
            snes = (Snes){.cart = &cart, .ram = g_ram, .ppu = g_ppu, .dma = g_dma,
                          .inIrq = true, .autoJoyRead = trial & 8, .vIrqEnabled = true};
            dma_reset(g_dma);
            ppu_reset(g_ppu);
            static const uint16 pos[] = {0, 1, 63, 64, 959, 960, 1023, 1024, 1300, 1363};
            snes_setBeamPosition(&snes, pos[trial / 4 % 10], trial / 40 % 2 ? 114 : 219);
        }
        if (address == 0x808e01 || address == 0x8083c9) {
            dma_reset(g_dma);
            ppu_reset(g_ppu);
        }
        dsp1_reset(cart.dsp1);
        if (item_or_rear_walk()) {
            rear_calls = 0;
            setup_plane();
        }
        if (address == 0x80c836 || address == 0x80ca64) {
            setup_projection(xyz);
        }
        g_main_cpu_cycles_estimate = 0;
        g_sr_current_guest_block = 0;
        bool vector = raster && trial >= 512;
        int result = -1;
        if (vector) {
            g_cpu._flag_I = 0;
            g_cpu._flag_D = trial & 1;
            g_cpu.host_return_valid = (trial >> 1) & 1;
            test_vector(0x800000 | (trial * 57 & 0xffff));
        } else result = sr_call_row(&g_cpu, g_cpu.S, "race-test", &site);
        if (item_or_rear_walk()) {
            if (rear_calls != (enabled ? callback_limit : 1)) fail("unexpected rear selector count");
            if (g_ram[0x1efa] != rear_count || g_ram[0x1efb]) fail("unexpected rear visibility");
            if (rear_rejected && (g_ram[rear_rejected + 0x36] != 0x40 ||
                                  g_ram[rear_rejected + 0x37] != 1)) fail("missing distance marker");
        }
        if (enabled && callback_count[0] != callback_count[1]) fail("different number of continuations");
        if (is_walk() && callback_count[enabled] != callback_limit) fail("missing object callback");
        if (address == 0x80cca1 && sprite_calls[enabled] != (int)!(trial & 1))
            fail("unexpected sprite call count");
#ifdef SNESRECOMP_REGION_TEST
        bool expect_hook = pass == 2;
#else
        bool expect_hook = !vector;
#endif
        if (result != -1 || (expect_hook && (visits < 1 || !allowed)) || g_recomp_stack_top || g_cpu_return_scope)
            fail("unexpected call, guard miss or unbalanced return");
        if (check_video) {
            static Ppu ppu;
            static Dma dma;
            static Snes machine;
            if (!enabled) {
                ppu = *g_ppu;
                dma = *g_dma;
                machine = snes;
            } else {
                for (unsigned i = 0; i < sizeof ppu; ++i)
                    if (((uint8 *)&ppu)[i] != ((uint8 *)g_ppu)[i]) {
                        fprintf(stderr, "ppu+%x  %02x / %02x\n", i, ((uint8 *)&ppu)[i], ((uint8 *)g_ppu)[i]);
                        fail("raster PPU state");
                    }
                if (memcmp(&dma, g_dma, sizeof dma)) fail("raster DMA state");
                if (memcmp(&machine, &snes, sizeof machine)) fail("raster beam or IRQ state");
            }
        }
        if (address == 0x8083c9) {
            static uint16 cgram[kPpuCgramEntries];
            static DmaChannel channel;
            static uint8 pointer;
            if (!enabled) {
                memcpy(cgram, g_ppu->cgram, sizeof cgram);
                channel = g_dma->channel[0];
                pointer = g_ppu->cgramPointer;
                bool full = initial[0xe8a] || initial[0xe8b] ||
                            (initial[0x126] == 10 && !initial[0x17e] && (initial[0x38] & 7) == 7);
                unsigned end = full ? 0 : (initial[0x38] & 1 ? 0xb6 : 0x96);
                if (pointer != end || channel.aAdr != (full ? 0x3c80 :
                        (initial[0x38] & 1 ? 0x3bec : 0x3bac)))
                    fail("palette DMA did not run");
            } else if (pointer != g_ppu->cgramPointer || memcmp(cgram, g_ppu->cgram, sizeof cgram) ||
                       memcmp(&channel, g_dma->channel, sizeof channel))
                fail("DMA or CGRAM");
        }
        if (address == 0x808e01) {
            static uint16 vram[0x8000];
            static DmaChannel channel;
            static uint16 pointer;
            if (!enabled) {
                memcpy(vram, g_ppu->vram, sizeof vram);
                channel = g_dma->channel[0];
                pointer = g_ppu->vramPointer;
                if (initial[0x4a] && !pointer) fail("DMA never advanced the VRAM address");
            } else if (pointer != g_ppu->vramPointer || memcmp(vram, g_ppu->vram, sizeof vram) ||
                       memcmp(&channel, g_dma->channel, sizeof channel))
                fail("DMA or VRAM");
        }
        if (dsp1_stalled(cart.dsp1) || dsp1_diverged(cart.dsp1)) fail("DSP-1 lockstep");
        SaveLoadInfo info = {.func = capture, .saving = true};
        saved[enabled] = 0;
        dsp1_saveload(cart.dsp1, &info);
        if (!enabled) {
            memcpy(reference, g_ram, sizeof reference);
            expected = g_cpu;
            cycles = g_main_cpu_cycles_estimate;
            block = g_sr_current_guest_block;
        } else {
            if (saved[0] != saved[1] || memcmp(state[0], state[1], saved[0])) fail("DSP state");
            for (size_t i = 0; i < sizeof reference; i++)
                if (reference[i] != g_ram[i]) {
                    fprintf(stderr, "WRAM %05zx  %02x / %02x\n", i, reference[i], g_ram[i]);
                    fail("WRAM");
                }
            if (memcmp(&expected, &g_cpu, sizeof expected) || cycles != g_main_cpu_cycles_estimate ||
                block != g_sr_current_guest_block) {
                fprintf(stderr, "cycles %llu / %llu, block %06x / %06x, P %02x / %02x\n",
                    (unsigned long long)cycles, (unsigned long long)g_main_cpu_cycles_estimate,
                    block, g_sr_current_guest_block, expected.P, g_cpu.P);
                for (size_t i = 0; i < sizeof g_cpu; ++i)
                    if (((uint8 *)&expected)[i] != ((uint8 *)&g_cpu)[i])
                        fprintf(stderr, "cpu+%zx  %02x / %02x\n", i, ((uint8 *)&expected)[i], ((uint8 *)&g_cpu)[i]);
                fail("CPU state");
            }
        }
    }
}

int main(int argc, char **argv)
{
#ifdef SNESDS_PACKED_IR_BYTES
    if (argc != 4) fail("expected smk.sfc dsp1.bin packed-records.bin");
    load(argv[3], test_records, sizeof test_records);
#else
    if (argc != 3) fail("expected smk.sfc dsp1.bin");
#endif
    load(argv[1], rom, sizeof rom);
    load(argv[2], firmware, sizeof firmware);
    g_snes = &snes;
    g_rom = rom;
    snes.cart = &cart;
    snes.ram = g_ram;
    snes.ppu = g_ppu = ppu_init();
    snes.dma = g_dma = dma_init(&snes);
    cart.snes = &snes;
    cart.type = SR_CART_MAPPING_HIROM;
    cart.romSize = sizeof rom;
    cart.rom = rom;
    if (!cart_attach_dsp1_program(&cart, &g_sr_dsp1_program, firmware, sizeof firmware))
        fail("DSP-1 attach");
    const unsigned entries[] = {0x80c91c, 0x80cd1c, 0x80c2e5, 0x80ccd2, 0x80c309, 0x80c3c4,
                                0x80c45e, 0x808abb, 0x81ba4a, 0x81bac9, 0x81b964, 0x81fa61,
                                0x80bc1c, 0x80bc7e, 0x80bc86, 0x80bc8b, 0x80bd56,
                                0x80bd5e, 0x80bd66, 0x80bd6e, 0x80bd76, 0x819751, 0x8196e3, 0x80f64e, 0x80f68d,
                                0x80801f, 0x80f8f8, 0x818200, 0x8182e1, 0x8182e8, 0x8182cf, 0x818328,
                                0x818179, 0x8181c4, 0x8181c9, 0x80877b, 0x80ad5e, 0x80a2a3, 0x808eed, 0x808e60, 0x808e91,
                                0x80e509, 0x80b1be, 0x80bae9, 0x80bb7e, 0x80861a, 0x808621,
                                0x80c128, 0x80c7ba, 0x80c7f2, 0x80c836, 0x80ca64, 0x80a4d0,
                                0x80fa5a,
                                0x80879a, 0x80890d, 0x80f930, 0x80c730, 0x808e01,
                                0x80c70d, 0x808f82, 0x8083c9, 0x80af8f, 0x80ad48, 0x80cca1};
    for (size_t i = 0; i < sizeof entries / sizeof entries[0]; ++i) {
        address = entries[i];
#ifdef SNESRECOMP_REGION_TEST
        if (!find_fixture()) continue;
#endif
        uint32 root = address == 0x80bae9 ? 0x80bad7 : address == 0x80bb7e ? 0x80bb6c : address;
        const DispatchEntry *row = NULL;
        for (unsigned k = 0; k < g_dispatch_table_count; k++)
            if (g_dispatch_table[k].pc24 == root) row = &g_dispatch_table[k];
        if (!row) fail("dispatch row unavailable");
        unsigned cases = address == 0x80801f ? 1024 : 512;
        for (trial = 0; trial < cases; trial++) run(row);
        if (is_walk()) {
            uint32 saved_seed = seed; /* Preserve the existing cases at later entries. */
            for (; trial < WALK_CASES + (address == 0x80bae9 ? FRONT_ITEMS : REAR_CASES); trial++) run(row);
            seed = saved_seed;
        }
#ifdef SNESRECOMP_REGION_TEST
        check_counts();
#endif
        printf("%06x: %u matched\n", address, trial);
        fflush(stdout);
    }
#ifndef SNESRECOMP_REGION_TEST
    printf("DSP-1 checked accesses: %llu\n", (unsigned long long)dsp1_checked_accesses(cart.dsp1));
    if (!dsp1_checked_accesses(cart.dsp1)) fail("DSP oracle inactive");
#endif
    ppu_free(g_ppu);
    dma_free(g_dma);
    dsp1_free(cart.dsp1);
    return 0;
}
