/* Native equivalents of the stock race routines. The generated entries
 * still own activation records and run the decoded body on a guard miss. */
#include "snesrecomp/game/cpu.h"
#include "snesrecomp/game/generated_support.h"
#include "snesrecomp/game/trace.h"
#include "snesrecomp/game/runtime.h"
#include "core/recomp_hw.h"
#include "runner/runner_internal.h"
#include "runner/runner_state_internal.h"
#include "snes/snes.h"
#include "snes/dma.h"
#include "snes/ppu.h"
#include <string.h>

#if defined(__arm__) && defined(__GNUC__) && !defined(__clang__)
#define RACE_CODE __attribute__((target("thumb"), optimize("O2")))
#else
#define RACE_CODE
#endif

static inline unsigned byte_pair(const uint8 *p)
{
    return p[0] | (unsigned)p[1] << 8;
}

static inline void put_pair(uint8 *p, unsigned value)
{
    p[0] = value;
    p[1] = value >> 8;
}

/* A 16-bit load on ARM9 requires even alignment. The guards check the
 * RAM base, object and output cursor. Stack pushes and the height field
 * may straddle words, so those use the byte helpers above. */
static inline unsigned word(const uint8 *p)
{
#if defined(__GNUC__) && __BYTE_ORDER__ == __ORDER_LITTLE_ENDIAN__
    uint16 value;
    __builtin_memcpy(&value, __builtin_assume_aligned(p, 2), sizeof value);
    return value;
#else
    return byte_pair(p);
#endif
}

static inline void put(uint8 *p, uint16 value)
{
#if defined(__GNUC__) && __BYTE_ORDER__ == __ORDER_LITTLE_ENDIAN__
    __builtin_memcpy(__builtin_assume_aligned(p, 2), &value, sizeof value);
#else
    put_pair(p, value);
#endif
}

static inline void nz(CpuState *cpu, uint16 value)
{
    cpu->_flag_N = value >> 15;
    cpu->_flag_Z = !value;
}

/* Compact ALU operations keep live flags in mirrors. Only certain
 * instructions refresh the corresponding bits of the cached P byte.
 * Match both representations, even when they differed on entry. */
static inline void cache_nz(CpuState *cpu, uint16 value)
{
    cpu->P = (cpu->P & ~0x82) | ((value >> 8) & 0x80) | (value ? 0 : 2);
}

static inline uint16 add(CpuState *cpu, uint16 a, uint16 b, unsigned carry)
{
    unsigned sum = (unsigned)a + b + carry;
    cpu->_flag_C = sum >> 16;
    cpu->_flag_V = (~(a ^ b) & (a ^ sum) & 0x8000) != 0;
    return sum;
}

static bool can_finish(const CpuState *cpu)
{
    return g_cpu_entry_hrv[g_recomp_stack_top - 1] &&
           g_cpu_entry_s[g_recomp_stack_top - 1] == cpu->S && cpu->S < 0x1ffe &&
           (!g_cpu_return_scope || cpu->S <= g_cpu_return_scope->entry_stack);
}

static bool ready_in_bank(CpuState *cpu, RecompCompiledEntry entry, bool rts, unsigned bank)
{
#if SNESRECOMP_TRACE || SNESRECOMP_TRACE_RECORDER || SNESRECOMP_WATCHDOG || \
    SNESRECOMP_COUNT_WATCHDOG_HEADERS || SNESRECOMP_BLOCK_TRACE_MODE != SNESRECOMP_BLOCK_TRACE_LATEST
    return false;
#endif
    int top = g_recomp_stack_top;
    if (entry.compiled_m || entry.compiled_x || cpu->m_flag || cpu->x_flag ||
        cpu->emulation || cpu->_flag_D || cpu->D || cpu->PB != bank ||
        !cpu->ram || ((uintptr_t)cpu->ram & 1) || top <= 0 ||
        top >= kRuntimeRecompStackCapacity || !sr_unobserved_wram(0))
        return false;

    /* Match the runtime's balanced short return. Unwinds, adjusted
     * returns and frames outside low WRAM need the original epilogue. */
    return !rts || can_finish(cpu);
}

static inline bool ready_bank(CpuState *cpu, RecompCompiledEntry entry, bool rts, unsigned bank)
{
    return (cpu->DB & 0x7f) == (bank & 0x7f) && ready_in_bank(cpu, entry, rts, bank);
}

static inline bool ready(CpuState *cpu, RecompCompiledEntry entry, bool rts)
{
    return ready_bank(cpu, entry, rts, 0x80);
}

static inline RecompReturn finish(CpuState *cpu, uint32 block)
{
    cpu->S += 2;
    cpu_trace_block(cpu, block);
    return RECOMP_RETURN_NORMAL;
}

/* Read each indirect target once, from the live table in PB. Known
 * straight-line suffixes can share this activation. For all other
 * targets the wrapper preserves normal return ownership and dispatch. */
static inline uint16 advance(CpuState *cpu)
{
    cpu->X += 2;
    nz(cpu, cpu->X);
    cache_nz(cpu, cpu->X);
    return cpu_read16_bank_wrap(cpu, cpu->PB, cpu->X);
}

static RecompReturn transfer(CpuState *cpu, uint16 pc, uint32 site)
{
    if (!g_cpu_entry_hrv[g_recomp_stack_top - 1]) cpu->host_return_valid = 0;
    cpu_hle_tailcall_request(((uint32)cpu->PB << 16) | pc, site);
    return RECOMP_RETURN_TAILCALL;
}

static RecompReturn read_projection(CpuState *cpu);
static RecompReturn clip(CpuState *cpu);

static inline bool object_ok(unsigned offset)
{
    /* Keep fields through $BC in WRAM and separate from direct-page scratch. */
    return !(offset & 1) && offset >= 0x100 && offset < 0x1f00;
}

bool SmkSpriteReady(CpuState *cpu, RecompCompiledEntry entry)
{
    return ready(cpu, entry, false) && object_ok(word(cpu->ram + 0xb4)) &&
           cpu->S >= 0x101 && cpu->S < 0x2000 &&
           !(cpu->ram[0x3c] & 1) && word(cpu->ram + 0x3c) >= 0x100 && word(cpu->ram + 0x3c) <= 0x1ff0;
}

/* $C128. Emit four sprite slots, including the hidden-slot coordinates.
 * Preserve PHX's stack bytes and the carry rotated into the tile index. */
static RACE_CODE void sprite_body(CpuState *cpu)
{
    uint8 *r = cpu->ram, *obj = r + word(r + 0xb4);
    put_pair(r + cpu->S - 1, cpu->X);
    unsigned h = word(obj + 0x32);
    put(r + 0x1e, word(obj + 0x34));
    h = h < 0x8000 ? 0xffe0 : h < 0xff20 ? 0xff00 : h - 0x20;
    put(r + 0x1c, h);

    unsigned angle = obj[0x2b];
    unsigned tile = angle & 0x78;
    if (angle & 0x80) tile ^= 0x79;
    uint16 base = cpu_read16(cpu, cpu->DB, word(obj + 0x84) ? 0xc0d6 : 0xc0d4);
    put(obj + 0x36, add(cpu, base, (tile >> 2) | ((tile & 1) << 15), 0));

    unsigned dir = word(obj + 0xbc);
    unsigned attr = word(r + 0x1a) | ((dir >> 1) & 0x4000);
    put(r + 0x1a, attr);
    bool small = (uint16)(dir << 1) >= 0x140;
    put(r, small ? 0xffff : 0);
    cpu->Y = (dir & 0x1e) == 0 || (dir & 0x1e) == 0x1e ? 0xc21f : 0xc217;
    unsigned cursor = word(r + 0x3c);
    uint8 *out = r + cursor;
    if ((word(obj + 0x82) && !word(r + 0x1ee4)) || (obj[0x10] & 0x20)) {
        for (unsigned i = 0; i < 16; i += 4) put(out + i, 0xe0e0);
    } else {
        cpu_mirrors_to_p(cpu); /* SEP/REP */
        unsigned pos = (r[0x1e] << 8) | r[0x1c];
        if (small) {
            put(out, pos + 0xb08);
            for (unsigned i = 4; i < 16; i += 4) put(out + i, 0xe0e0);
        } else {
            unsigned flip = attr & 0x4000 ? 4 : 0;
            unsigned right = pos + 16;
            unsigned down = right + 0x1000 + (right >> 16);
            put(out + flip, pos);
            put(out + (4 ^ flip), right);
            put(out + (12 ^ flip), down);
            put(out + (8 ^ flip), down - 16);
        }
        for (unsigned i = 0; i < 4; i++)
            put(out + 4 * i + 2, cpu_read16(cpu, cpu->DB, cpu->Y + 2 * i) ^ attr);
    }
    cpu->P &= ~CPU_P_C;
    cpu->A = cursor + 16;
    put(r + 0x3c, cpu->A);
    cpu->_flag_C = cpu->_flag_V = 0;
    cpu->X = byte_pair(r + cpu->S - 1);
    cpu_trace_block(cpu, 0x80c1f8);
}

RACE_CODE RecompReturn SmkSprite(CpuState *cpu, RecompCompiledEntry entry)
{
    (void)entry;
    sprite_body(cpu);
    uint16 pc = advance(cpu);
    if (pc == 0xca64 && can_finish(cpu)) return read_projection(cpu);
    return transfer(cpu, pc, 0x80c202);
}

bool SmkProjectReady(CpuState *cpu, RecompCompiledEntry entry)
{
    return ready(cpu, entry, false) && object_ok(word(cpu->ram + 0xb4));
}

bool SmkGroundReady(CpuState *cpu, RecompCompiledEntry entry);
RecompReturn SmkGround(CpuState *cpu, RecompCompiledEntry entry);

static inline void sprite_attribute(CpuState *cpu)
{
    uint8 *r = cpu->ram, *obj = r + word(r + 0xb4);
    put_pair(r + cpu->S - 1, cpu->X);
    unsigned mask = 0;
    if (word(obj + 0x86)) {
        cpu->Y = (r[0x38] & 7) * 2;
        cpu->_flag_C = 0;
        mask = cpu_read16(cpu, cpu->DB, 0xcd0c + cpu->Y);
    }
    cpu->A = mask ^ word(obj + 0x14);
    put(r + 0x1a, cpu->A);
    cpu_trace_block(cpu, 0x80cd02);
}

static RACE_CODE RecompReturn project_tail(CpuState *cpu, RecompCompiledEntry entry,
                                          uint16 pc, uint32 site)
{
    /* $CCF1 prepares the sprite attribute. PLX and the next PHX leave
     * observable bytes, including when the following target is unknown. */
    if (pc == 0xccf1 && cpu->S >= 0x101 && cpu->S < 0x2000) {
        sprite_attribute(cpu);
        site = 0x80cd09;
        pc = advance(cpu);
    }
    if (pc == 0xc128 && SmkSpriteReady(cpu, entry)) return SmkSprite(cpu, entry);
    if (pc == 0xc836 && can_finish(cpu)) return clip(cpu);
    return transfer(cpu, pc, site);
}

/* $C7BA projects on the ground, $C7F2 includes height. The guard inside
 * the shared DSP helper checks firmware state and interception. A miss
 * uses the same seven bus bytes in command order. */
static RACE_CODE void project_submit(CpuState *cpu, bool height)
{
    uint8 *r = cpu->ram;
    cpu->Y = cpu->X;
    cpu->X = word(r + 0xb4);
    uint8 *obj = r + cpu->X;
    cpu_mirrors_to_p(cpu); /* SEP/REP */
    unsigned x = (word(obj + 0x18) << 2) | (obj[0x17] >> 6);
    unsigned y = (word(obj + 0x1c) << 2) | (obj[0x1b] >> 6);
    put(r, word(obj + 0x1a) << 2);
    if (height) {
        cpu->P &= ~CPU_P_C;
        unsigned z = byte_pair(obj + 0x1f) >> 6;
        cpu->A = (z + 0xfe00) ^ 0xfe00;
        cpu->_flag_C = z >> 9;
        cpu->_flag_V = 0;
    } else {
        cpu->A = 0;
        cpu->_flag_C = (obj[0x1d] >> 6) & 1;
    }
#ifdef SNESRECOMP_DSP1_DIRECT_PROJECTION
    struct Dsp1 *dsp = sr_dsp1_project06_begin(cpu, 6);
    if (dsp) {
        sr_dsp1_project06_submit(dsp, x, y, cpu->A);
    } else
#endif
    {
        cpu_write8(cpu, cpu->DB, 0x6000, 6);
        cpu_write16(cpu, cpu->DB, 0x6000, x);
        cpu_write16(cpu, cpu->DB, 0x6000, y);
        cpu_write16(cpu, cpu->DB, 0x6000, cpu->A);
    }
    put(r + 0x1a, 0);
    cpu->X = cpu->Y;
}

RACE_CODE RecompReturn SmkProject(CpuState *cpu, RecompCompiledEntry entry)
{
    bool height = entry.entry_pc24 == 0x80c7f2;
    project_submit(cpu, height);
    uint8 *r = cpu->ram, *obj = r + word(r + 0xb4);
    cpu_trace_block(cpu, entry.entry_pc24);
    uint32 site = height ? 0x80c833 : 0x80c7ef;
    uint16 pc = advance(cpu);
    if (pc == 0xf930 && SmkGroundReady(cpu, entry)) return SmkGround(cpu, entry);
    /* $E4D0 optionally changes the object's attributes before $C2FC.
     * Read the next live list entry after each write, including in RAM. */
    if (pc == 0xe4d0) {
        cpu->A = word(r + 0x124);
        cpu->_flag_C = cpu->A >= 0x13;
        if (cpu->A == 0x13) {
            cpu->Y = word(r + 0xb4);
            cpu->A = 0x400;
            put(obj + 0x14, cpu->A);
        }
        /* The emitted INX pair updates only the live N/Z mirrors.
         * Cached P still reflects the last LDA or LDY. */
        cache_nz(cpu, cpu->A);
        cpu_trace_block(cpu, 0x80e4e2);
        site = 0x80e4e4;
        cpu->X += 2;
        nz(cpu, cpu->X);
        pc = cpu_read16_bank_wrap(cpu, cpu->PB, cpu->X);
    }
    if (pc == 0xc2fc) {
        cpu->Y = cpu->X;
        cpu->A = word(obj + 0x14);
        put(r + 0x1a, cpu->A);
        cpu_trace_block(cpu, 0x80c2fc);
        site = 0x80c306;
        pc = advance(cpu);
    }
    return project_tail(cpu, entry, pc, site);
}

static inline uint16 projection_read(CpuState *cpu, uint8 bank, uint16 address)
{
#ifdef SNESRECOMP_DSP1_DIRECT_PROJECTION
    return sr_dsp1_project06_read(cpu, bank, address, 2);
#else
    return cpu_read16(cpu, bank, address);
#endif
}

static inline uint16 projection_x(CpuState *cpu)
{
    while (!(projection_read(cpu, 0, 0x7000) & 0x8000)) {}
    return projection_read(cpu, cpu->DB, 0x6000);
}

static inline uint16 projection_y(CpuState *cpu, unsigned base, unsigned offset)
{
    unsigned sum = base + word(cpu->ram + offset);
    return add(cpu, sum, projection_read(cpu, cpu->DB, 0x6000), sum >> 16);
}

bool SmkClipReady(CpuState *cpu, RecompCompiledEntry entry)
{
    return ready(cpu, entry, true) && object_ok(word(cpu->ram + 0xb4));
}

/* $C836. Only accepted objects continue the display list. Culling has
 * three distinct flag results and only two paths set the distance marker. */
static RACE_CODE RecompReturn clip_body(CpuState *cpu, uint16 *resume)
{
    uint8 *r = cpu->ram;
    cpu->Y = cpu->X;
    cpu->X = word(r + 0xb4);
    uint8 *obj = r + cpu->X;
    cpu->P &= ~CPU_P_C;
    unsigned x = projection_x(cpu);
    uint16 h = (r[0xc9] & 0x80) ? ~x - 0x7f : x - 0x80;
    put(r + 0x1c, h);
    put(obj + 0x2c, h);
    uint16 v = projection_y(cpu, 0xff00, 0x98);
    put(r + 0x1e, v);
    put(obj + 0x38, v);
    put(obj + 0x2e, v);
    unsigned d = projection_read(cpu, cpu->DB, 0x6000);
    put(r + 0x18, d);
    put(obj + 6, d);
    cpu->_flag_C = 1;
    if (d < 0x300) {
        cpu->A = add(cpu, v, 0x120, 0);
        if (cpu->A >= 0xc0) {
            cpu->_flag_C = 1;
            cache_nz(cpu, v); /* LDA updates P, CMP updates the mirrors. */
            nz(cpu, cpu->A - 0xc0);
            return finish(cpu, 0x80c8b0);
        }
        cpu->A = add(cpu, h, 0x110, 0);
        if (cpu->A >= 0x120) {
            cpu->_flag_C = 1;
            cache_nz(cpu, h);
            nz(cpu, cpu->A - 0x120);
            return finish(cpu, 0x80c8b0);
        }
        unsigned count = word(r + 0x1ef8);
        cpu->_flag_C = count >= word(r + 0x1efc);
        if (!cpu->_flag_C) {
            cpu->A = count + 1;
            put(r + 0x1ef8, cpu->A);
            cpu->X = cpu->Y;
            cpu_trace_block(cpu, 0x80c8a1);
            uint16 pc = advance(cpu);
            if (!resume) return transfer(cpu, pc, 0x80c8a8);
            *resume = pc;
            return RECOMP_RETURN_TAILCALL;
        }
    }
    cpu->A = 0x140;
    put(obj + 0x30, cpu->A);
    cache_nz(cpu, cpu->A);
    nz(cpu, cpu->A);
    return finish(cpu, 0x80c8b0);
}

static RecompReturn clip(CpuState *cpu)
{
    return clip_body(cpu, NULL);
}

RecompReturn SmkClip(CpuState *cpu, RecompCompiledEntry entry)
{
    (void)entry;
    return clip(cpu);
}

bool SmkReadProjectionReady(CpuState *cpu, RecompCompiledEntry entry)
{
    return SmkClipReady(cpu, entry);
}

/* $CA64 consumes the same three DSP words without the clipping test. */
static RACE_CODE RecompReturn read_projection(CpuState *cpu)
{
    cpu->P &= ~CPU_P_C;
    cpu->X = word(cpu->ram + 0xb4);
    uint8 *obj = cpu->ram + cpu->X;
    put(obj + 0x32, projection_x(cpu) - 0x70);
    put(obj + 0x34, projection_y(cpu, 0xfee7, 0x9a));
    cpu->A = projection_read(cpu, cpu->DB, 0x6000);
    put(obj + 0xe, cpu->A);
    cache_nz(cpu, cpu->A);
    nz(cpu, cpu->A);
    return finish(cpu, 0x80ca6d);
}

RecompReturn SmkReadProjection(CpuState *cpu, RecompCompiledEntry entry)
{
    (void)entry;
    return read_projection(cpu);
}

bool SmkVectorReady(CpuState *cpu, RecompCompiledEntry entry)
{
    return ready(cpu, entry, true) && object_ok(cpu->X);
}

/* $A4D0. Integrate the 32-bit magnitude, clamp negative values, then
 * consume both command $04 outputs. Negation leaves ADC's C/V intact. */
static RACE_CODE void vector_body(CpuState *cpu)
{
    uint8 *obj = cpu->ram + cpu->X;
    cpu_mirrors_to_p(cpu); /* SEP/REP */
    cpu->P &= ~CPU_P_C;
    cpu_write8(cpu, 0, 0x6000, 4);
    cpu_write16(cpu, 0, 0x6000, word(obj + 0xa2));
    unsigned low = word(obj + 0xe8) + word(obj + 0xec);
    uint16 high = add(cpu, word(obj + 0xea), word(obj + 0xee), low >> 16);
    if (high & 0x8000) high = low = 0;
    put(obj + 0xe8, low);
    put(obj + 0xea, high);
    cpu_write16(cpu, 0, 0x6000, high);
    while (!(cpu_read16(cpu, 0, 0x7000) & 0x8000)) {}
    put(obj + 0x22, cpu_read16(cpu, 0, 0x6000));
    cpu->A = -cpu_read16(cpu, 0, 0x6000);
    put(obj + 0x24, cpu->A);
    cache_nz(cpu, -cpu->A); /* The second LDA is the last full N/Z write. */
    nz(cpu, cpu->A);
}

RecompReturn SmkVector(CpuState *cpu, RecompCompiledEntry entry)
{
    (void)entry;
    vector_body(cpu);
    return finish(cpu, 0x80a500);
}

static inline unsigned surface_offset(unsigned y, unsigned x)
{
    return ((y << 4) & 0x3f80) | (x >> 3);
}

static bool ordinary_surface(const uint8 *r, unsigned offset)
{
    if (!object_ok(offset)) return false;
    const uint8 *obj = r + offset;
    unsigned y = (uint16)(word(obj + 0x1c) - 1), x = word(obj + 0x18);
    if (word(obj + 0x20) >= 4 || y >= 0x400 || x >= 0x400) return true;
    /* Special terrain calls a second routine. Decline before changing state. */
    return !(r[0xb00 + r[0x10000 + surface_offset(y, x)]] & 0x80);
}

/* $FA5A. Use the live track and surface tables. The normal path writes
 * only a byte of the terrain field and leaves the high byte untouched. */
static RACE_CODE uint32 surface(CpuState *cpu)
{
    uint8 *r = cpu->ram, *obj = r + cpu->X;
    cpu->P &= ~CPU_P_C;
    cpu->_flag_C = 0;
    if (word(obj + 0x20) >= 4) {
        cpu->A = 0x40;
        put(obj + 0x68, cpu->A);
        cache_nz(cpu, cpu->A);
        nz(cpu, cpu->A);
        return 0x80faa7;
    }
    cpu->Y = cpu->X;
    unsigned y = (uint16)(word(obj + 0x1c) - 1), x = word(obj + 0x18);
    if (y < 0x400) put(r, (y << 4) & 0x3f80);
    if (y >= 0x400 || x >= 0x400) {
        obj[0x10] |= 1;
        cpu->A = r[0xb00] & 0x20 ? r[0xb00] : 0x26;
        put(obj + 0x68, cpu->A);
        cache_nz(cpu, cpu->A);
        nz(cpu, cpu->A);
        return 0x80fac3;
    }
    cpu_mirrors_to_p(cpu); /* SEP/REP */
    cpu->A = surface_offset(y, x);
    put(r + 2, cpu->A);
    obj[0x68] = r[0xb00 + r[0x10000 + cpu->A]];
    obj[0x10] &= 0xfe;
    put(obj + 0x58, cpu->A);
    cache_nz(cpu, cpu->A);
    nz(cpu, cpu->A);
    return 0x80fa91;
}

bool SmkSurfaceReady(CpuState *cpu, RecompCompiledEntry entry)
{
    return ready(cpu, entry, true) && ordinary_surface(cpu->ram, cpu->X);
}

RecompReturn SmkSurface(CpuState *cpu, RecompCompiledEntry entry)
{
    (void)entry;
    return finish(cpu, surface(cpu));
}

/* The next three routines leave PHX, PHA or JSR bytes on the stack. Keep
 * these writes separate from the scratch area, surface map and vehicle. */
static bool separate_stack(const CpuState *cpu, unsigned offset)
{
    unsigned s = cpu->S;
    return s >= 0x104 && s < 0x1ffe && (s < 0x700 || s >= 0x1204) &&
           (s < offset || s >= offset + 0x104);
}

bool SmkGroundReady(CpuState *cpu, RecompCompiledEntry entry)
{
    if (!ready(cpu, entry, true)) return false;
    const uint8 *r = cpu->ram;
    unsigned offset = word(r + 0xb4);
    if (!separate_stack(cpu, offset) || !ordinary_surface(r, offset)) return false;
    return (word(r + offset + 0x5a) & 0xc000) != 0x8000;
}

/* $F930. Both short calls to FA5A share the ordinary terrain case.
 * Special contact events and recovery from the negative state stay decoded. */
static RACE_CODE bool ground_body(CpuState *cpu)
{
    uint8 *r = cpu->ram;
    put_pair(r + cpu->S - 1, cpu->X);
    cpu->X = word(r + 0xb4);
    uint8 *state = r + cpu->X + 0x5a;
    bool clear = state[1] & 0x40;
    cpu->_flag_V = clear;
    put_pair(r + cpu->S - 3, clear ? 0xf961 : 0xf939);
    surface(cpu);
    if (clear) put(state, 0);
    else cpu->A = word(state);
    cpu->X = byte_pair(r + cpu->S - 1);
    return clear;
}

RACE_CODE RecompReturn SmkGround(CpuState *cpu, RecompCompiledEntry entry)
{
    uint8 *r = cpu->ram;
    bool clear = ground_body(cpu);
    cpu_trace_block(cpu, clear ? 0x80f982 : 0x80f959);
    uint16 pc = advance(cpu);
    uint32 site = clear ? 0x80f987 : 0x80f95c;
    if (pc == 0xeb29) {
        /* $EB29 only advances effect timers on the rotating kart slot.
         * That slot can take any of the original timer branches. */
        unsigned kart = word(r + 0xb4);
        unsigned selected = 0x1000 | ((r[0x38] & 7) << 8);
        if (kart == selected) return transfer(cpu, pc, site);
        put_pair(r + cpu->S - 1, cpu->X);
        cpu->A = selected;
        cpu->_flag_C = selected >= kart;
        cpu_trace_block(cpu, 0x80eb92);
        site = 0x80eb95;
        pc = advance(cpu);
    }
    if (pc == 0xc6e3) return finish(cpu, 0x80c6e3);
    if (pc == 0xccf1) return project_tail(cpu, entry, pc, site);
    return transfer(cpu, pc, site);
}

static inline bool ordinary_move(const CpuState *cpu)
{
    const uint8 *r = cpu->ram, *obj = r + cpu->X;
    /* The optional interaction at $87D9 must return without changing
     * velocity. Preserve the original routine for either player collision. */
    return (word(obj + 0x10) & 0xc000) || word(obj + 0xea) < 0x80 ||
           word(obj + 0xa0) ||
           (cpu->X != word(r + 0x1094) && cpu->X != word(r + 0x1194));
}

bool SmkMoveReady(CpuState *cpu, RecompCompiledEntry entry)
{
    if (!ready(cpu, entry, true) || !object_ok(cpu->X) || !separate_stack(cpu, cpu->X))
        return false;
    return ordinary_move(cpu);
}

/* $879A. Add two signed 8.8 velocities to 16.16 coordinates. The high
 * halves see carry from the fractional adds, including negative motion. */
RACE_CODE RecompReturn SmkMove(CpuState *cpu, RecompCompiledEntry entry)
{
    (void)entry;
    uint8 *r = cpu->ram, *obj = r + cpu->X;
    put_pair(r + cpu->S - 1, 0x879c);
    unsigned low = word(obj + 0x16) + (obj[0x22] << 8);
    put(obj + 0x16, low);
    uint16 x = word(obj + 0x18) + (int8_t)obj[0x23] + (low >> 16);
    put(obj + 0x18, x);
    put(r + 0xa, x);
    unsigned old_y = word(obj + 0x1c);
    put(r + 0xe, old_y);
    low = word(obj + 0x1a) + (obj[0x24] << 8);
    put(obj + 0x1a, low);
    uint16 dy = (int8_t)obj[0x25];
    cpu->A = add(cpu, dy, old_y, low >> 16);
    put(obj + 0x1c, cpu->A);
    put(r + 0xc, cpu->A);
    cpu->P &= ~CPU_P_C;
    cache_nz(cpu, 0xff00); /* Last cached load before AND, XBA and ADC. */
    nz(cpu, cpu->A);
    return finish(cpu, 0x8087d1);
}

static inline unsigned zone_index(const uint8 *r)
{
    return (word(r + 0xa) >> 4) | ((word(r + 0xc) << 2) & 0xffc0);
}

static inline bool same_zone(const CpuState *cpu)
{
    const uint8 *r = cpu->ram, *obj = r + cpu->X;
    /* An unchanged zone avoids both event handlers. Other paths can
     * involve a checkpoint transition, a penalty or a special tile. */
    unsigned index = zone_index(r);
    return word(r + 0xa) < 0x400 && index < 0x1000 &&
           !(obj[0xe3] & 0x80) && obj[0xdc] < 0x7f && r[0x15000 + index] == obj[0xdc];
}

bool SmkZoneReady(CpuState *cpu, RecompCompiledEntry entry)
{
    if (!ready(cpu, entry, true) || !object_ok(cpu->X) || !separate_stack(cpu, cpu->X))
        return false;
    return same_zone(cpu);
}

RACE_CODE RecompReturn SmkZone(CpuState *cpu, RecompCompiledEntry entry)
{
    (void)entry;
    uint8 *r = cpu->ram, *obj = r + cpu->X;
    obj[0x10] &= 0xfc;
    put(r + 0xa, word(r + 0xa) >> 4);
    put_pair(r + cpu->S - 1, cpu->X);
    cpu->A = obj[0xdc];
    cpu->Y = word(obj + 0xe2);
    cpu->_flag_C = cpu->_flag_Z = 1;
    cpu->_flag_N = 0;
    cpu_mirrors_to_p(cpu);
    return finish(cpu, 0x808985);
}

bool SmkSelectReady(CpuState *cpu, RecompCompiledEntry entry)
{
    return ready(cpu, entry, false) && object_ok(word(cpu->ram + 0xb4)) &&
           ((cpu->X >= 0x8000 && cpu->X <= 0xfff6) || cpu->X <= 0x1ff6);
}

/* $C730 and $C70D select a live display list by view, distance, capacity and
 * current vehicle. Follow the live projection or ground path. */
RACE_CODE RecompReturn SmkSelect(CpuState *cpu, RecompCompiledEntry entry)
{
    uint8 *r = cpu->ram;
    cpu->Y = cpu->X;
    bool second = entry.entry_pc24 == 0x80c70d;
    cpu->_flag_V = (r[second ? 0xcb : 0xc9] >> 6) & 1;
    unsigned offset = 8;
    uint32 site = 0x80c76c;
    if (!cpu->_flag_V) {
        unsigned o = word(r + 0xb4);
        cpu->A = word(r + (second ? 0x1efa : 0x1ef8));
        if (word(r + o + (second ? 14 : 6)) < word(r + 0xfba) && cpu->A < word(r + 0x1efc)) {
            offset = 2;
            site = second ? 0x80c726 : 0x80c749;
            cpu->_flag_C = 0;
        } else {
            put(r + o + (second ? 0x36 : 0x30), 0x140);
            cpu->A = 0x1000 | ((r[0x38] & 7) << 8);
            cpu->_flag_C = cpu->A >= o;
            offset = cpu->A == o ? 4 : 6;
            site = offset == 4 ? 0x80c760 : 0x80c766;
        }
    }
    cpu->X = cpu_read16(cpu, cpu->DB, cpu->Y + offset);
    nz(cpu, cpu->X);
    cache_nz(cpu, cpu->X);
    cpu_trace_block(cpu, site - 3);
    uint16 pc = cpu_read16_bank_wrap(cpu, cpu->PB, cpu->X);
    if (pc == 0xc6e3 && can_finish(cpu)) return finish(cpu, 0x80c6e3);
    if (pc == 0xf930 && SmkGroundReady(cpu, entry)) return SmkGround(cpu, entry);
    if (pc == 0xc7ba || pc == 0xc7f2) {
        entry.entry_pc24 = 0x800000 | pc;
        return SmkProject(cpu, entry);
    }
    return transfer(cpu, pc, site);
}

/* $E509. A hidden object or disabled view returns immediately. A full
 * visible list issues a separate DSP transaction and stays generated. */
bool SmkObjectViewReady(CpuState *cpu, RecompCompiledEntry entry)
{
    if (!ready(cpu, entry, false)) return false;
    const uint8 *r = cpu->ram;
    unsigned obj = word(r + 0xb4), view = word(r + 0xb8);
    if (!object_ok(obj) || (view != 0 && view != 2)) return false;
    if ((r[obj + 9] & 0x80) || (r[0xc9 + view] & 0x40)) return can_finish(cpu);
    return word(r + 0x1ef8 + view) < word(r + 0x1efc);
}

RecompReturn SmkObjectView(CpuState *cpu, RecompCompiledEntry entry)
{
    uint8 *r = cpu->ram;
    cpu->Y = cpu->X;
    unsigned o = word(r + 0xb4), view = word(r + 0xb8);
    unsigned flags = word(r + o + 8);
    if ((flags & 0x8000) || (r[0xc9 + view] & 0x40)) {
        bool hidden = (flags & 0x8000) != 0;
        cpu->X = hidden ? o : view;
        if (!hidden) flags = word(r + 0xc8 + view);
        cpu->_flag_N = flags >> 15;
        cpu->_flag_V = (flags >> 14) & 1;
        cpu->_flag_Z = !(cpu->A & flags);
        cache_nz(cpu, cpu->X);
        return finish(cpu, 0x80e527);
    }
    cpu->A = word(r + 0x1ef8 + view);
    cpu->_flag_V = cpu->_flag_C = 0;
    cpu_trace_block(cpu, 0x80e51e);
    uint16 pc = advance(cpu);
    if (pc == 0xc7f2 || pc == 0xc7ba) {
        entry.entry_pc24 = 0x800000 | pc;
        return SmkProject(cpu, entry);
    }
    return transfer(cpu, pc, 0x80e521);
}

/* Channel zero is programmed synchronously. Keep the original DMA
 * start and completion path, including the channel side effects. When
 * nobody observes the register writes, set the descriptor in place.
 * Each CPU access (byte or word) still advances the runtime clock once. */
static bool video_ready(const CpuState *cpu)
{
    return g_snes && g_dma && g_ppu && g_snes->dma == g_dma &&
           g_snes->ppu == g_ppu && g_snes->ram == cpu->ram &&
           !g_snes_register_write_hook && !g_dma_start_trace_hook &&
           !sr_runner_event_enabled(SR_EVENT_MASK_DMA);
}

static inline void video_access(unsigned n)
{
    g_main_cpu_cycles_estimate += n * RTL_HARDWARE_ACCESS_CYCLE_ESTIMATE;
}

static inline DmaChannel *video_mode(unsigned mode, unsigned port)
{
    DmaChannel *ch = &g_dma->channel[0];
    ch->mode = mode;
    ch->fixed = ch->decrement = ch->unusedBit = ch->indirect = ch->fromB = false;
    ch->bAdr = port;
    return ch;
}

static inline void video_start(void)
{
    video_access(1);
    dma_startDma(g_dma, 1, false);
    dma_run_to_idle(g_dma);
}

bool SmkVramQueueReady(CpuState *cpu, RecompCompiledEntry entry)
{
    /* Six bytes per descriptor, consumed backwards. A malformed byte
     * count can wrap through the queue, so leave it to the original. */
    return ready(cpu, entry, true) && video_ready(cpu) && cpu->S >= 0x100 &&
           (cpu->S < 0xe9a || cpu->S >= 0xfa0) && cpu->ram[0x4a] % 6 == 0;
}

/* $8E01. Preserve the order of every register write and DMA trigger.
 * Read each new descriptor only after the preceding transfer completes. */
RACE_CODE RecompReturn SmkVramQueue(CpuState *cpu, RecompCompiledEntry entry)
{
    (void)entry;
    uint8 *r = cpu->ram;
    cpu_trace_block(cpu, 0x808e01);
    cpu_mirrors_to_p(cpu);
    r[cpu->S--] = cpu->P;
    cpu->m_flag = cpu->x_flag = 1;
    DmaChannel *ch = video_mode(1, 0x18);
    ppu_write(g_ppu, 0x15, 0x80);
    video_access(3);
    cpu->Y = 1;
    uint8 value = 0x80;
    for (cpu->X = r[0x4a]; cpu->X; cpu->X -= 6) {
        const uint8 *q = r + 0xe9a + cpu->X;
        cpu_trace_block(cpu, 0x808e19);
        ppu_write(g_ppu, 0x16, q[0]);
        ppu_write(g_ppu, 0x17, q[1]);
        ch->aAdr = word(q + 2);
        ch->aBank = q[4];
        ch->size = value = q[5];
        video_access(7);
        video_start();
    }
    cpu->A = (cpu->A & 0xff00) | value;
    r[0x4a] = 0;
    cpu->P = r[++cpu->S];
    cpu_p_to_mirrors(cpu);
    return finish(cpu, 0x808e4b);
}

/* $8EED and $8F82. The original code owns every change to the VRAM upload queue.
 * Even the no-change path increments the scan counter and returns X. */
static inline uint16 kart_offset(uint16 a)
{
    return ((a << 8) | (a >> 8)) | 0x1000;
}

static inline bool sprite_cached(const uint8 *kart, bool second)
{
    return !word(kart + 0x10) ||
           word(kart + (second ? 0x36 : 0x30)) == word(kart + (second ? 0xbc : 0xba));
}

bool SmkUnchangedReady(CpuState *cpu, RecompCompiledEntry entry)
{
    unsigned index = kart_offset(cpu->A);
    return ready(cpu, entry, true) && object_ok(index) &&
           sprite_cached(cpu->ram + index, entry.entry_pc24 == 0x808f82);
}

static inline void cached_sprite(CpuState *cpu, const uint8 *kart, bool second)
{
    uint8 *r = cpu->ram;
    put(r + 0x1e, word(r + 0x1e) + 1);
    cpu->A = word(kart + 0x10);
    if (cpu->A) {
        cpu->A = word(kart + (second ? 0x36 : 0x30));
        cpu->_flag_C = 1;
    }
    cpu->X = word(r + 0x4a);
    nz(cpu, cpu->X);
    cache_nz(cpu, cpu->X);
}

RACE_CODE RecompReturn SmkUnchanged(CpuState *cpu, RecompCompiledEntry entry)
{
    bool second = entry.entry_pc24 == 0x808f82;
    cached_sprite(cpu, cpu->ram + kart_offset(cpu->A), second);
    return finish(cpu, second ? 0x808f7f : 0x808eea);
}

bool SmkPaletteReady(CpuState *cpu, RecompCompiledEntry entry)
{
    return ready(cpu, entry, true) && video_ready(cpu);
}

/* $83C9. Select the full CGRAM transfer or one of two alternating slices.
 * The same DMA engine still performs every transfer, including repeats. */
RACE_CODE RecompReturn SmkPalette(CpuState *cpu, RecompCompiledEntry entry)
{
    (void)entry;
    uint8 *r = cpu->ram;
    bool full = word(r + 0xe8a) != 0;
    if (!full && word(r + 0x126) == 10 && !word(r + 0x17e) && (r[0x38] & 7) == 7) {
        full = true;
        cpu->_flag_C = 1;
    }
    DmaChannel *ch = video_mode(2, 0x22);
    if (full) {
        cpu_trace_block(cpu, 0x808413);
        put(r + 0xe8a, 0);
        ch->size = 0x200;
        ch->aAdr = 0x3a80;
        ppu_write(g_ppu, 0x21, 0);
        cpu->A = 0x2201;
    } else {
        cpu_trace_block(cpu, 0x8083e7);
        ch->size = 0x2c;
        cpu->_flag_C = r[0x38] & 1;
        ch->aAdr = cpu->_flag_C ? 0x3bc0 : 0x3b80;
        ppu_write(g_ppu, 0x21, cpu->_flag_C ? 0xa0 : 0x80);
        cpu->A = 1;
        cpu_trace_block(cpu, 0x80842f);
    }
    ch->aBank = 0x7e;
    video_access(5);
    video_start();
    cpu->_flag_N = cpu->_flag_Z = 0;
    cpu_mirrors_to_p(cpu);
    return finish(cpu, full ? 0x808413 : 0x80842f);
}

/* $AF8F. Normal steering only. Status effects can call $B70A and must
 * keep their own physics. Bound the turn-rate table and stack scratch. */
bool SmkHeadingReady(CpuState *cpu, RecompCompiledEntry entry)
{
    if (!ready(cpu, entry, true) || !object_ok(cpu->X) || !separate_stack(cpu, cpu->X))
        return false;
    const uint8 *obj = cpu->ram + cpu->X;
    return !(word(obj + 0xe2) & 0xa00) && word(obj + 0xc8) < 0x100;
}

static RACE_CODE uint32 heading_body(CpuState *cpu)
{
    uint8 *r = cpu->ram, *obj = r + cpu->X;
    uint16 current = word(obj + 0xa2), target = word(obj + 0x2a);
    cpu->P |= CPU_P_C; /* SEC updates cached P, arithmetic uses the live mirrors. */
    uint16 diff = add(cpu, target, (uint16)~current, 1);
    if (diff) {
        cpu->_flag_C = diff >= (diff & 0x8000 ? 0xf800 : 0x800);
        if (diff >= 0x800 && diff < 0xf800) {
            if (!(diff & 0x8000)) cpu->P &= ~CPU_P_C;
            cache_nz(cpu, current);
            cpu->A = add(cpu, current, diff & 0x8000 ? 0xfa00 : 0x600, 0);
        } else {
            cpu->A = target;
            cache_nz(cpu, target);
        }
        nz(cpu, cpu->A);
        put(obj + 0xa2, cpu->A);
        return 0x80afbb;
    }

    target = word(obj + 0xfa);
    diff = add(cpu, target, (uint16)~current, 1);
    cpu->_flag_C = diff >= (diff & 0x8000 ? 0xfe00 : 0x200);
    bool step = diff >= 0x200 && diff < 0xfe00;
    if (step) {
        /* Both callers of $AFF9 pass a negative magnitude. Its unsigned
         * clamp to $01FF always selects column $0E on these two edges. */
        bool negative = diff & 0x8000;
        put_pair(r + cpu->S - 1, negative ? 0xafd8 : 0xafe5);
        put(r + 0x12, 14);
        cpu->Y = (word(obj + 0xc8) << 1) + 14;
        uint16 amount = word(r + 0x6d0 + cpu->Y);
        cpu->P &= ~CPU_P_C;
        cache_nz(cpu, amount);
        cpu->A = add(cpu, current, negative ? (uint16)-amount : amount, 0);
    } else {
        cpu->A = target;
        cache_nz(cpu, target);
    }
    nz(cpu, cpu->A);
    put(obj + 0xa2, cpu->A);
    put(obj + 0x2a, cpu->A);
    return step ? 0x80afe6 : 0x80afca;
}

RecompReturn SmkHeading(CpuState *cpu, RecompCompiledEntry entry)
{
    (void)entry;
    return finish(cpu, heading_body(cpu));
}

/* Avoid aliasing list state, the steering table and guest scratch with
 * nested calls. Both the low and the upper WRAM stacks are valid. */
static inline bool race_stack(uint16 s)
{
    return (s >= 0x190 && s < 0x600) || (s >= 0x1f40 && s < 0x1ffe);
}

/* Both the ordinary driver and the opponent update use the same ground
 * handler. Other states can trigger sounds, motion changes or item events. */
static bool ordinary_handling(const uint8 *r, const uint8 *obj)
{
    unsigned mode = word(obj + 0xae), controls = obj[0xc4];
    if ((word(obj + 0x10) & 0x1000) || word(obj + 0xa0) ||
        (word(r + 0x2c) >= 6 && mode == 0x5a) ||
        (word(obj + 0xe2) & 0x1a00) || (word(obj + 0xe0) & 0xe081))
        return false;
    if ((controls & 4) ? !(controls & 0x20) : (controls & 8) && !(controls & 0x10))
        return false;
    /* Below $40 only the two empty $B3B5 handlers are covered. */
    return mode >= 0x40 || (mode < 0x20 && ((mode & 15) == 4 || (mode & 15) == 10));
}

static inline uint16 handling_body(uint8 *obj)
{
    unsigned controls = word(obj + 0xc4), mode = word(obj + 0xae);
    put(obj + 0xca, (controls & 0x8000) && (controls & 0x300) && (controls & 0x30)
                     ? word(obj + 0xca) + 1 : 0);
    obj[0x11] &= ~8;
    if (mode >= 0x40 && mode < 0x8000) put(obj + 0xb0, mode & 0x1e);
    return mode;
}

bool SmkHandlingReady(CpuState *cpu, RecompCompiledEntry entry)
{
    return ready(cpu, entry, true) && race_stack(cpu->S) &&
           cpu->X >= 0x1000 && cpu->X <= 0x1700 && !(cpu->X & 0xff) &&
           ordinary_handling(cpu->ram, cpu->ram + cpu->X);
}

/* $B1BE. The PHX/JMP/PLX selects $B3B7, then $B49D takes the $B520
 * exit. Preserve the nested return word or the final PHX over it. */
RACE_CODE RecompReturn SmkHandling(CpuState *cpu, RecompCompiledEntry entry)
{
    (void)entry;
    unsigned mode = handling_body(cpu->ram + cpu->X);
    put_pair(cpu->ram + cpu->S - 1, mode < 0x20 ? cpu->X : 0xb3f3);
    cpu->A = mode < 0x20 ? mode & 15 : mode < 0x8000 ? mode & 0x1e : mode;
    cpu->_flag_C = mode < 0x8000 ? mode >= 0x40 : word(cpu->ram + 0x2c) >= 6;
    cache_nz(cpu, mode);
    nz(cpu, mode < 0x20 ? cpu->X : cpu->A);
    return finish(cpu, mode < 0x20 ? 0x80b3b5 : 0x80b425);
}

/* $AD48 calls $B1BE, $AF8F, $A4D0 and conditionally $B7EB. Only take
 * the $B3B7 ground path and the $B520 exit from $B49D. Other states
 * can launch an effect, change velocity, or switch the movement type. */
static bool ordinary_opponent(const uint8 *r, unsigned x)
{
    const uint8 *obj = r + x;
    unsigned type = word(obj + 0x12);
    return word(obj + 0x10) && type <= 14 && !(type & 1) &&
           word(obj + 0xc8) < 0x100 && ordinary_handling(r, obj);
}

bool SmkOpponentReady(CpuState *cpu, RecompCompiledEntry entry)
{
    return ready(cpu, entry, true) && race_stack(cpu->S) &&
           cpu->X >= 0x1000 && cpu->X <= 0x1700 && !(cpu->X & 0xff) &&
           ordinary_opponent(cpu->ram, cpu->X);
}

/* $B7EB changes the palette only when its signed counter reaches zero.
 * Preserve the JSR and stack scratch left behind by the nested calls. */
static void opponent_palette(CpuState *cpu, uint8 *obj)
{
    uint8 *r = cpu->ram;
    uint16 count = word(obj + 0xc6);
    put_pair(r + cpu->S - 1, 0xad5c);
    if (count && count != 1 && count != 0xffff) {
        cpu->A = count + (count & 0x8000 ? 1 : -1);
        cache_nz(cpu, count);
    } else {
        unsigned speed = word(obj + 0xea);
        unsigned offset = ((speed < 0x800 ? speed : 0x7ff) >> 5) & 0x3e;
        uint16 delay = cpu_read16(cpu, cpu->DB, 0xb85d + offset);
        cpu->Y = offset;
        cpu->A = delay;
        cpu->_flag_C = 0;
        if (count) {
            put(obj + 0xc6, count == 1 ? -delay : delay);
            cpu->Y = word(obj + 0x12);
            uint16 color = cpu_read16(cpu, cpu->DB, 0xb837 + cpu->Y);
            put_pair(r + cpu->S - 3, cpu->X);
            cpu->A = count == 1 ? 0x35a9 : 0x2525;
            put(r + 0x3a80 + color, cpu->A);
        } else {
            put_pair(r + cpu->S - 3, 0xb811);
        }
        cache_nz(cpu, cpu->A);
    }
    if (count != 1 && count != 0xffff) put(obj + 0xc6, cpu->A);
    nz(cpu, cpu->A);
}

RACE_CODE RecompReturn SmkOpponent(CpuState *cpu, RecompCompiledEntry entry)
{
    (void)entry;
    uint8 *r = cpu->ram, *obj = r + cpu->X;
    unsigned mode = handling_body(obj);
    put_pair(r + cpu->S - 3, mode < 0x20 ? cpu->X : 0xb3f3);

    /* The shared bodies omit their RTS. Heading can still push a nested
     * return at $AFF9, so it must see the caller's emulated stack depth. */
    cpu->S -= 2;
    heading_body(cpu);
    put_pair(r + cpu->S + 1, 0xad54);
    cpu_trace_block(cpu, 0x80a4d0);
    vector_body(cpu);
    cpu->S += 2;
    cpu->A = word(r + 0x17e);
    cache_nz(cpu, cpu->A);
    nz(cpu, cpu->A);
    if (!cpu->A) opponent_palette(cpu, obj);
    return finish(cpu, 0x80ad5d);
}

/* $CCA1. On the verified US ROM, the first driver's list at $CC29
 * selects $CAEB when the signed view flag is set and bit 5 is clear.
 * Prove the whole prefix before any writes. Other lists, visual effects,
 * bank $81 events and animation handlers retain normal dispatch. */
static bool display_link(unsigned addr)
{
    return addr == 0xb0 || (addr >= 0x1000 && addr <= 0x1e00 && !(addr & 0x7f));
}

/* The item routine at $81:B387 either returns without touching memory
 * or runs a countdown. Keep item use and icon animation on the original
 * path, including the tick that follows a new table pointer. */
static bool display_item_ready(const uint8 *r)
{
    unsigned t = word(r + 0xd78);
    switch (r[0xd71] >> 4) {
    case 0xc: case 0xd:
        return (word(r + 0x1010) & 0x820) || word(r + 0x1072) || !(r[0x28] & 0x80);
    case 0xa: case 0xb: case 0xe: case 0xf:
        return t && t <= 0x8000 && !(r[0x28] & 0x80) && ((t - 1) & 3);
    case 0x8:
        return t == 0;
    default:
        return !(r[0xd71] & 0x80);
    }
}

bool SmkDisplayReady(CpuState *cpu, RecompCompiledEntry entry)
{
    /* Always ends in a tail transfer. Its target owns the return. */
    if (!ready(cpu, entry, false) || cpu->X != 0xcc29 || !race_stack(cpu->S)) return false;
    const uint8 *r = cpu->ram;
    if (word(r + 0xb8) || word(r + 0xb4) != 0x1000 ||
        !(r[0xad] & 0x80) || word(r + 0x1e96) || !display_item_ready(r) ||
        (r[0x1f06] & 0x10)) return false;

    const uint8 *obj = r + 0x1000;
    if ((obj[0x10] & 0x20) || (word(obj + 0x8c) & 0x4002) ||
        word(obj + 0x52) || (obj[0x5b] & 0x80) || word(obj + 0x86) ||
        (word(obj + 0xe0) & 0x3f40) || !ordinary_surface(r, 0x1000))
        return false;
    /* $D6BB follows both neighbors. $D7C0 selects $CB01 only at index 0. */
    if (!display_link(word(obj)) || !display_link(word(obj + 2)) ||
        word(obj + 0x70) || byte_pair(obj + 0x1f)) return false;
    /* $CF47 -> $D4A3 -> $D37A -> $D444 and $D007. Restrict the two
     * indirect jump tables to their known ordinary, grounded exits. */
    unsigned mode = word(obj + 0xae);
    if (word(obj + 0xa0) || (mode & 1) || word(obj + 0xe4) >= 0x400 ||
        (obj[0xe2] & 0x28)) return false;
    unsigned function = mode & 0x7e;
    return function < 0x20 || (function >= 0x40 && function <= 0x52);
}

/* $EAA7 and the simple $D7E2/$D580 exits. */
static void display_status(uint8 *r, uint8 *obj)
{
    unsigned bits = word(obj + 0x4e) & ~0x20;
    if (word(obj + 0xac) == 0x10) bits |= 0x20;
    if ((obj[0x61] & 0x80) && word(obj + 0xe4) >= 0x100) obj[0x61] &= 0x7f;
    unsigned blink = word(obj + 0x82);
    if (blink) put(obj + 0x82, blink - 1);
    if (word(r + 0x2c) != 6) {
        bits = (bits & ~8) | (word(r + 0xe00) ? 8 : 0);
        unsigned timer = word(obj + 0x84);
        if (timer == 0x40) r[0xd3] |= 0x20;
        if (timer && timer < 0x8000) {
            put(obj + 0x84, timer - 1);
            bits = (bits & ~0x10) | (timer == 1 ? 0x10 : 0);
        }
    }
    put(obj + 0x4e, bits);
}

/* $E88A and $D6BB. Preserve the CPY carry in the vertical test, and
 * reload the second neighbor after a possible write to the first. */
static void display_neighbors(uint8 *r, uint8 *obj)
{
    uint16 turn = word(obj + 0x9e);
    if ((r[0x21] & 1) || (!(r[0x21] & 2) && (turn & 0x8000))) {
        if (turn != 7) ++turn;
    } else if ((r[0x21] & 2) || turn) {
        if (turn != 0xfff9) --turn;
    }
    put(obj + 0x9e, turn);
    if (word(r + 0x2c) == 6 || !word(obj + 0xea)) return;
    unsigned prev = word(obj);
    if (prev != 0xb0 && !(obj[0x89] & 0x80) && !(obj[0x13] & 0x30) &&
        (uint16)(word(r + prev + 0x2e) + 0xc1) < 0x60) {
        unsigned x = word(r + prev + 0x2c);
        if (x >= 0xff00) obj[0x89] |= x >= 0xff80 ? 0xa0 : 0xc0;
    }
    unsigned next = word(obj + 2);
    if (next == 0xb0) return;
    uint8 *other = r + next;
    if ((other[0x13] | other[0x89]) & 0x80 || (word(other + 0x30) & 0x7fff)) return;
    unsigned x = word(other + 0x2c);
    if (x >= 0xff00) other[0x89] |= x >= 0xff80 ? 0xc0 : 0xa0;
}

/* $CD9C uses a signed adjustment from a live animation table. The
 * carry into ADC is clear after the masked index is doubled. */
static void display_height(CpuState *cpu, uint8 *obj, uint16 base)
{
    uint8 *r = cpu->ram;
    unsigned speed = word(obj + 0xea), mode = word(obj + 0xae), index = 0;
    if (word(r + 0x126)) {
        if (mode < 0x40 || mode >= 0x80 || speed < 0x80) return;
        index = mode & 0x1f;
    } else {
        if (speed < 0x100) return;
        unsigned step = word(obj + 0x62);
        if (step) {
            step = step >= 7 ? 0 : step + 1;
            put(obj + 0x62, step);
            put(r + 0x1e, add(cpu, base, cpu_read16(cpu, cpu->DB, 0xce07 + 2*step), 0));
            return;
        }
        if (mode == 0x42) {
            put(obj + 0x62, 1);
            return;
        }
    }
    uint16 table = cpu_read16(cpu, cpu->DB, 0xce17 + index);
    put(r, table);
    uint16 delta = cpu_read16(cpu, cpu->DB, table + (r[0x38] & 7)*2);
    put(r + 0x1e, add(cpu, base, delta, 0));
}

RACE_CODE RecompReturn SmkDisplay(CpuState *cpu, RecompCompiledEntry entry)
{
    (void)entry;
    uint8 *r = cpu->ram, *obj = r + 0x1000, *stack = r + cpu->S;
    display_status(r, obj);
    cpu->X = 0x1000;
    cpu->_flag_V = (obj[0x5b] >> 6) & 1;
    surface(cpu);
    if (obj[0x5b] & 0x40) put(obj + 0x5a, 0);
    /* $CCE1 loads DB=$81, calls $81:B387 and restores DB=$80.
     * Later calls overwrite all of its guest stack scratch. */
    if ((r[0xd71] & 0xa0) == 0xa0) put(r + 0xd78, word(r + 0xd78) - 1);
    else if ((r[0xd71] & 0xf0) == 0x80) r[0xd71] |= 0x40;
    cpu->DB = 0x80;
    display_neighbors(r, obj);
    cpu->_flag_V = 0; /* $D7C4 adds zero to the list cursor. */
    put(r + 0x18, 0x108);
    put(obj + 6, 0x108);
    put(r + 0x1e, 0xff66);
    put(obj + 0x2e, 0xff66);
    put(obj + 0x38, 0xff66);
    put(r + 0x1c, 0xff80);
    put(obj + 0x2c, 0xff80);
    display_height(cpu, obj, 0xff66);

    unsigned facing = word(obj + 0xba);
    put(r + 0x1e3e, facing);
    unsigned frame = (facing & 0x7fff) >> 1;
    unsigned index = frame & 15;
    if (frame >= 0xb0) index = cpu_read8(cpu, cpu->DB, 0xcf3f + index);
    put(r + 0x1e3c, cpu_read8(cpu, cpu->DB, 0xcf2f + index));
    put(r + 0xfb8, word(obj + 0x84) ? 0xd252 : word(r + 0xfa0));
    obj[0xe2] &= ~0x10;
    put(obj + 0x8e, 0);
    put(r + 0x1e44, 0);
    put(r + 0x1e42, 0);
    /* Preserve the final guest stack image from the nested $CF47 calls. */
    put_pair(stack - 9, 0xd383);
    put_pair(stack - 7, 0xd503);
    put_pair(stack - 5, 0x1e00);
    put_pair(stack - 3, 0xcff0);
    put_pair(stack - 1, 0xcb09);
    put(r + 0x1a, word(obj + 0x14));

    /* $CA86. The sprite callback has its own indexed JSR, returns and
     * width handling. Resume at the selected list without replaying work. */
    cpu->A = word(obj + 0x82);
    cpu->_flag_C = 0;
    cpu->P &= ~CPU_P_C;
    if (cpu->A) {
        cpu->_flag_C = r[0x38] & 1;
        cpu->A = word(r + 0x38) >> 1;
    }
    cpu->X = cpu->Y = cpu->_flag_C ? 0xcb1b : 0xcb11;
    nz(cpu, cpu->X);
    cache_nz(cpu, cpu->X);
    cpu_trace_block(cpu, 0x80caab);
    return transfer(cpu, cpu_read16_bank_wrap(cpu, cpu->PB, cpu->X), 0x80caaf);
}

/* $861A and $8621 prepare the two views. The second entry also advances
 * the previous view's scroll registers. The original ROM owns all tables. */
bool SmkCameraReady(CpuState *cpu, RecompCompiledEntry entry)
{
    if (!ready(cpu, entry, true) || !race_stack(cpu->S)) return false;
    unsigned view = entry.entry_pc24 == 0x808621 ? 2 : 0;
    unsigned mode = word(cpu->ram + 0xa4 + view);
    unsigned flags = word(cpu->ram + 0xac + view);
    if (mode != 2 && !(flags & 0x8000) && (mode || !(flags & 0x4000))) return true;
    unsigned slot = word(cpu->ram + 0xa8 + view);
    return object_ok(slot) && separate_stack(cpu, slot);
}

/* Two ROL pairs copy the top two fractional bits into the coordinate.
 * The second pair leaves the low word of the Y calculation in scratch. */
static inline void camera_position(uint8 *r, unsigned view, unsigned kart)
{
    const uint8 *o = r + kart;
    unsigned x = word(o + 0x18), y = word(o + 0x1c);
    put(r + 0x88 + view, (x << 2) | (o[0x17] >> 6));
    put(r, (word(o + 0x1a) << 2) | ((x >> 13) & 2) | (y >> 15));
    put(r + 0x8c + view, (y << 2) | (o[0x1b] >> 6));
}

/* $8632. Preserve the two bytes left by PHA even when $B789 was called. */
static void camera_angle(CpuState *cpu, unsigned view, unsigned kart, unsigned mode)
{
    uint8 *r = cpu->ram;
    uint16 angle;
    if (mode) {
        uint16 flip = word(r + 0x94 + (view ^ 2)) ^ 0x8000;
        put(r + 0x94 + view, flip);
        angle = -flip;
    } else {
        uint16 flags = word(r + 0xac + view);
        if (flags & 0x4000) {
            if (flags & 0x2000) {
                if (word(r + kart + 0xa6)) {
                    put(r + 0xdc + view, word(r + kart + 0xaa));
                } else {
                    put(r + 0xdc + view, 0);
                    put(r + 0xac + view, flags & 0xcfff);
                }
            }
            put(r + 0x94 + view, word(r + kart + 0xa4) + word(r + 0xdc + view));
        }
        angle = word(r + 0x94 + view);
    }

    unsigned rolled = (angle << 2) | ((angle >> 6) & 2) | (angle >> 15);
    put_pair(r + cpu->S - 3, rolled);
    put(r + 0x70 + view, (angle >> 7) & 0x1ff);
    cpu->Y = (angle >> 13) & 6;
    uint16 base = cpu_read16(cpu, cpu->DB, 0x86cc + cpu->Y);
    uint16 bias = cpu_read16(cpu, cpu->DB, 0x86d4 + view);
    put(r + 0x6a + view, add(cpu, base, (uint16)~bias, 1));
    put(r + 0x64 + view, (rolled >> 8) & 0xff);
    put(r + 0x76 + view, cpu_read16(cpu, cpu->DB, 0x86d8 + view));
}

/* CMP/ROR twice sign-extends both coordinates. The second ROR passes
 * bit 1 into the subtraction, independently for each axis. */
static inline uint16 camera_quarter(uint16 value)
{
    return (value >> 2) | (value & 0x8000 ? 0xc000 : 0);
}

RACE_CODE RecompReturn SmkCamera(CpuState *cpu, RecompCompiledEntry entry)
{
    uint8 *r = cpu->ram;
    unsigned view = entry.entry_pc24 == 0x808621 ? 2 : 0;
    if (view) {
        static const uint8 scroll[] = {0x4e, 0x54, 0x5a, 0x60, 0x72, 0x78, 0x66, 0x6c};
        for (unsigned i = 0; i < sizeof scroll; i++)
            put(r + scroll[i] + 2, word(r + scroll[i]));
    }
    cpu->X = view;
    cpu->Y = word(r + 0xa8 + view);
    unsigned mode = word(r + 0xa4 + view);
    cpu->_flag_C = mode >= 2;
    if (mode == 2 || (r[0xad + view] & 0x80)) {
        camera_position(r, view, cpu->Y);
        cpu->_flag_C = (r[cpu->Y + 0x1d] >> 6) & 1;
    }
    if (mode != 6) camera_angle(cpu, view, cpu->Y, mode);
    else cpu->_flag_C = 1;
    put_pair(r + cpu->S - 1, 0x862e);
    /* $ACB6. SEP/REP preserves overflow and carry until the DSP results.
     * Keep the actual waits and the side effects of all four reads. */
    cpu_mirrors_to_p(cpu);
    cpu_write8(cpu, 0, 0x6000, 2);
    uint16 x = word(r + 0x88 + view), y = word(r + 0x8c + view);
    cpu_write16(cpu, 0, 0x6000, x);
    cpu_write16(cpu, 0, 0x6000, y);
    cpu_write16(cpu, 0, 0x6000, 0);
    cpu_write16(cpu, 0, 0x6000, word(r + 0x7c + view) << 2);
    cpu_write16(cpu, 0, 0x6000, word(r + 0x84 + view));
    cpu_write16(cpu, 0, 0x6000, word(r + 0x94 + view));
    cpu_write16(cpu, 0, 0x6000, word(r + 0x80 + view));
    while (!(cpu_read16(cpu, 0, 0x7000) & 0x8000)) {}
    uint16 offset = word(r + 0x98 + view) + cpu_read16(cpu, 0, 0x6000);
    put(r + 0x9c + view, offset);
    uint16 limit = offset + cpu_read16(cpu, 0, 0x6000);
    put_pair(r + cpu->S - 1, 0xad03);
    if (limit >= (view ? 0x90 : 0x20)) limit = view ? 0x71 : 1;
    put(r + 0xa0 + view, limit);
    (void)cpu_read16(cpu, 0, 0x6000);
    put(r + 0x58 + view, camera_quarter(x));
    put(r + 0x4c + view, camera_quarter(x) - 0x80 + ((x >> 1) & 1));
    (void)cpu_read16(cpu, 0, 0x6000);
    uint16 q = camera_quarter(y);
    put(r + 0x5e + view, q);
    cpu->A = add(cpu, q, (uint16)~offset, (y >> 1) & 1) + 1;
    put(r + 0x52 + view, cpu->A);
    cpu->P |= CPU_P_C; /* SEC at $AD06 updates the cached carry. */
    cache_nz(cpu, y);
    nz(cpu, cpu->A);
    return finish(cpu, 0x80ad04);
}

/* $BAE9 and $BB7E merge two live lists. The second walk uses +$0A
 * for the first chain and +$02 for the other. Both use +$0E for depth.
 * Only speculate over aligned, ordinary WRAM. A callback may change
 * either cursor, either link or the CPU mode before the next comparison. */
typedef struct {
    uint16 left, right;
} RaceHeads;

static bool walk_heads(const uint8 *r, bool second, RaceHeads *heads)
{
    unsigned a = word(r + 0xff0), b = word(r + 0xff4);
    unsigned end = second ? 0xb4 : 0xb0;
    if (((a | b) & 1) || a > 0x1ff4 || b > 0x1ffc) return false;
    a = word(r + a + (second ? 10 : 2));
    b = word(r + b + 2);
    if (a == end && b == end + 16) return false;
    if ((a != end && !object_ok(a)) || (b != end + 16 && !object_ok(b))) return false;
    heads->left = a;
    heads->right = b;
    return true;
}

bool SmkWalkReady(CpuState *cpu, RecompCompiledEntry entry)
{
    RaceHeads heads;
    return ready(cpu, entry, false) && race_stack(cpu->S) &&
           walk_heads(cpu->ram, entry.entry_pc24 == 0x80bb7e, &heads);
}

#if defined(SMK_SCRIPT_CALLS)
#if defined(__arm__) && defined(__GNUC__) && !defined(__clang__)
#define SR_SCRIPT_ATTRIBUTES __attribute__((target("thumb"), optimize("Os")))
#endif
#include "script_calls.h"
#undef SR_SCRIPT_ATTRIBUTES
#endif

/* An indexed child may return nonlocally. The generated HLE wrapper
 * owns the parent's pop, so use the non-popping call boundary here.
 * The hardware return word is pushed before reading the target. */
static int walk_dispatch(CpuState *cpu, uint16 entry_s, uint32 site)
{
    CpuReturnScope scope;
    uint16 s = sr_call_enter(cpu, &scope, site + 2, site + 3, entry_s, 0, 0, NULL, site);
    uint32 target = 0x800000 | cpu_read16_bank_wrap(cpu, cpu->PB, cpu->X);
    if (!cpu_dispatch_has_entry(cpu, target)) {
        cpu_return_scope_end(&scope);
        cpu_trace_trapped_dispatch(cpu, target, site);
        return cpu_trace_unresolved_goto_trap(cpu, site, target,
            "unresolved indirect JSR target", "AOT call registry");
    }
    RecompReturn result = cpu_dispatch_paired_tail_from(cpu, target, cpu->S, 1, site);
    return sr_call_leave(cpu, &scope, result, s);
}

static int walk_call(CpuState *cpu, uint16 entry_s, uint32 site)
{
#if defined(SMK_SCRIPT_CALLS)
    int status = sr_try_script_call(cpu, entry_s, site);
    if (status != -2) return status;
#endif
    return walk_dispatch(cpu, entry_s, site);
}

static inline void push_callback(CpuState *cpu, uint32 site)
{
    put_pair(cpu->ram + cpu->S - 1, site + 2);
    cpu->S -= 2;
    cpu->host_return_valid = 1;
}

static inline void list_position(CpuState *cpu, uint16 x)
{
    cpu->X = x;
    nz(cpu, x);
    cache_nz(cpu, x);
}

/* $BB22 -> $C730. Only the three immutable kart lists have these
 * suffixes. Decide every exclusion before the first guest write.
 * Offscreen karts return here. If the projection is visible, the
 * unexecuted suffix inherits a genuine call scope at its original PC. */
static int driver_callback(CpuState *cpu, uint16 entry_s)
{
    const uint32 site = 0x80bb22;
    uint8 *r = cpu->ram;
    unsigned list = cpu->X, obj = word(r + 0xb4);
    bool timers = list == 0xcbbb;
    unsigned selected = 0x1000 | ((r[0x38] & 7) << 8);
    bool project = word(r + obj + 6) < word(r + 0xfba) &&
                   word(r + 0x1ef8) < word(r + 0x1efc);
    if ((!timers && list != 0xcb7d && list != 0xcb89) ||
        (r[0xc9] & 0x40) || obj < 0x1000 || obj > 0x1700 || (obj & 255) ||
        ((timers || !project) && obj == selected) ||
        (word(r + obj + 0x5a) & 0xc000) == 0x8000 || !ordinary_surface(r, obj))
        return walk_call(cpu, entry_s, site);

    uint16 s = cpu->S;
    push_callback(cpu, site);
    cpu->Y = list;
    cpu->_flag_V = 0;
    if (project) {
        cpu->A = word(r + 0x1ef8);
        cpu->_flag_C = 0;
        list_position(cpu, timers ? 0xcbc5 : 0xcb93);
        project_submit(cpu, false);
        list_position(cpu, cpu->X + 2);
    } else {
        put(r + obj + 0x30, 0x140);
        cpu->A = selected;
        cpu->_flag_C = selected >= obj;
        list_position(cpu, timers ? 0xcbdf : 0xcba9);
    }
    ground_body(cpu);
    list_position(cpu, cpu->X + 2);
    if (timers) {
        put_pair(r + cpu->S - 1, cpu->X);
        cpu->A = selected;
        cpu->_flag_C = selected >= obj;
        list_position(cpu, cpu->X + 2);
    }
    if (!project) {
        finish(cpu, 0x80c6e3);
        return -1;
    }
    sprite_attribute(cpu);
    list_position(cpu, cpu->X + 2);
    uint16 pc;
    if (clip_body(cpu, &pc) == RECOMP_RETURN_NORMAL) return -1;

    CpuReturnScope scope;
    cpu_return_scope_begin(&scope, cpu, site + 3, entry_s, 2);
    RecompReturn result = cpu_dispatch_paired_tail_from(cpu, 0x800000 | pc, cpu->S, 1, 0x80c8a8);
    return sr_call_leave(cpu, &scope, result, s);
}

#if !defined(SMK_SCRIPT_CALLS)
static bool front_item(CpuState *cpu, unsigned obj);
static bool rear_player(CpuState *cpu, unsigned obj);
enum RearList { REAR_KART, REAR_OBJECT, REAR_ITEM };
static bool rear_callback(CpuState *cpu, unsigned obj, enum RearList list);
#endif

/* The two immutable map lists in the verified US image both select
 * $CC1F when bit 6 is set. That list has no outgoing branch between
 * projection, attributes, the four OAM slots and the three DSP reads.
 * Rear view uses the guarded projection path below. Mutable lists and
 * unusual buffer placements retain the indexed dispatch boundary. */
static bool second_callback(CpuState *cpu, uint32 site)
{
    uint8 *r = cpu->ram;
    unsigned obj = word(r + 0xb4);
    if (obj < 0x1000 || obj >= 0x1e00 || (cpu->S >= 0x200 && cpu->S < 0x1f40)) return false;
    if (site == 0x80bbb2) {
#if !defined(SMK_SCRIPT_CALLS)
        if (cpu->X == 0xcc45) return rear_player(cpu, obj);
        if (cpu->X == 0xf263) return rear_callback(cpu, obj, REAR_ITEM);
#endif
        if (cpu->X != 0xcbf3 && cpu->X != 0xcbff) return false;
#if defined(SMK_SCRIPT_CALLS)
        if (!(r[0xcb] & 0x40)) return false;
#else
        if (!(r[0xcb] & 0x40)) return rear_callback(cpu, obj, REAR_KART);
#endif
        unsigned cursor = word(r + 0x3c);
        if ((cursor & 1) || cursor < 0x200 || cursor > 0x610) return false;
        push_callback(cpu, site);
        cpu->_flag_V = 1;
        cpu->X = 0xcc1f;
        project_submit(cpu, true);
        cpu->X = 0xcc21;
        sprite_attribute(cpu);
        cpu->X = 0xcc23;
        nz(cpu, cpu->X);
        cache_nz(cpu, cpu->X);
        sprite_body(cpu);
        read_projection(cpu);
        return true;
    }
#if !defined(SMK_SCRIPT_CALLS)
    if (site == 0x80bbc2 && r[0xcb] == 0x80 && cpu->X == 0xe4f9 && !(r[obj + 9] & 0x80))
        return rear_callback(cpu, obj, REAR_OBJECT);
#endif
    if (site != 0x80bbc2 || cpu->X < 0x8000 || cpu->X == 0xffff ||
        word(r + 0xb8) != 2 || !((r[0xcb] & 0x40) || (r[obj + 9] & 0x80)) ||
        cpu_read16_bank_wrap(cpu, 0x80, cpu->X) != 0xe509)
        return false;
    push_callback(cpu, site);
    SmkObjectView(cpu, (RecompCompiledEntry){0x80e509, 0, 0});
    return true;
}

RACE_CODE RecompReturn SmkWalk(CpuState *cpu, RecompCompiledEntry entry)
{
    const uint16 entry_s = g_cpu_entry_s[g_recomp_stack_top - 1];
    bool second = entry.entry_pc24 == 0x80bb7e;
    unsigned end = second ? 0xb4 : 0xb0, depth = second ? 14 : 6;
    RaceHeads pair;
    uint32 site = entry.entry_pc24;
#if defined(SMK_SCRIPT_CALLS)
    SrScriptBatch batch = {0};
#endif
    while (walk_heads(cpu->ram, second, &pair)) {
        uint8 *r = cpu->ram;
        unsigned left = pair.left, right = pair.right;
        bool take_left;
        if (left == end) {
            take_left = false;
            cpu->_flag_C = right >= end + 16;
        } else if (right == end + 16) {
            cpu->A = left;
            cpu->_flag_C = 1;
            take_left = true;
        } else {
            cpu->A = word(r + left + depth);
            take_left = cpu->A >= word(r + right + depth);
            cpu->_flag_C = take_left;
            if (take_left) cpu->A = left;
        }
        cpu->Y = take_left ? left : right;
        put(r + (take_left ? 0xff0 : 0xff4), cpu->Y);
        put(r + 0xb4, cpu->Y);
        bool alternate = second && take_left;
        cpu->X = word(r + cpu->Y + (alternate ? 12 : 4)) + 2;
        nz(cpu, cpu->X);
        cache_nz(cpu, cpu->X);
        site = !second ? 0x80bb22 : alternate ? 0x80bbb2 : 0x80bbc2;
        cpu_trace_block(cpu, site - 6);
#if defined(SMK_SCRIPT_CALLS)
        /* Only the pure list walk separates these calls. A hand-written
         * callback or an opaque dispatch ends the shared admission. */
        int status;
        if (second) {
            if (second_callback(cpu, site)) {
                batch.owner = NULL;
                continue;
            }
            status = sr_try_script_batch(cpu, entry_s, site, &batch);
            if (batch.owner) continue;
            if (status == -2) status = walk_dispatch(cpu, entry_s, site);
        } else {
            status = driver_callback(cpu, entry_s);
        }
#else
        if (second && second_callback(cpu, site)) continue;
        if (!second && cpu->X == 0xf245 && front_item(cpu, cpu->Y)) continue;
        int status = second ? walk_call(cpu, entry_s, site) : driver_callback(cpu, entry_s);
#endif
        if (status >= 0) return (RecompReturn)status;
        if (!ready(cpu, entry, false) || !race_stack(cpu->S)) break;
    }
    /* The join is also the exact restart point. Empty or unsupported
     * lists decline the next guard and run the original $EC30 and PLB/RTL.
     * No prior callback or cursor write is replayed. */
    return transfer(cpu, (uint16)entry.entry_pc24, site + 3);
}

/* $AD5E -> $B0D5 -> $B035. The normal AI update reads a terrain byte,
 * chooses a target speed, and looks up the corresponding acceleration.
 * Leave alternate handlers and the long vector call at $B0CF decoded. */
bool SmkPaceReady(CpuState *cpu, RecompCompiledEntry entry)
{
    if (!ready(cpu, entry, true) || !race_stack(cpu->S) || cpu->X < 0x1000 ||
        cpu->X > 0x1700 || (cpu->X & 0xff)) return false;
    const uint8 *obj = cpu->ram + cpu->X;
    unsigned active = word(obj + 0x10), modifier = word(obj + 0xda);
    return active && !(active & 3) && !word(obj + 0xac) &&
           word(obj + 0xc8) < 0x100 && (modifier ? modifier : word(obj + 0xe6)) < 0x100;
}

RACE_CODE RecompReturn SmkPace(CpuState *cpu, RecompCompiledEntry entry)
{
    (void)entry;
    uint8 *r = cpu->ram, *obj = r + cpu->X;
    unsigned col = word(obj + 0x18) >> 4;
    unsigned tile = ((word(obj + 0x1c) << 2) & 0xfc0) | col;
    put_pair(r + cpu->S - 3, cpu->X);
    put(r + 0x12, col);
    put(obj + 0xfa, (unsigned)r[0x14000 + tile] << 8);
    put(obj + 0xc4, 0x8000);

    unsigned index = (obj[0xc0] & 0x7f) * 2;
    unsigned terrain = (r[0x800 + index] & 3) * 2;
    unsigned table = word(obj + 0xda);
    table = table ? 0xb099 + table : 0xb0a1 + word(obj + 0xe6);
    uint16 target = byte_pair(r + 0x6b0 + terrain + word(obj + 0xc8))
                    + cpu_read16(cpu, cpu->DB, table);
    uint16 speed = word(obj + 0xea);
    cpu->P |= CPU_P_C;
    add(cpu, target, (uint16)~speed, 1);
    if (target < speed) {
        unsigned diff = speed - target;
        put_pair(r + cpu->S - 1, 0xb038);
        cpu->Y = ((diff < 512 ? diff : 511) >> 6) & 6;
        cpu->A = cpu_read16(cpu, cpu->DB, 0xb064 + cpu->Y);
        put(obj + 0xee, cpu->A);
        cpu->_flag_C = 0;
        cache_nz(cpu, cpu->A);
        nz(cpu, cpu->A);
        return finish(cpu, 0x80b057);
    }
    put_pair(r + cpu->S - 1, 0xb045);
    put(r + 0x10, 0x690);
    cpu->Y = 0x690 + (((speed < 1024 ? speed : 1023) >> 5) & 0x1e);
    cpu->A = word(r + cpu->Y);
    put(obj + 0xee, 0);
    put_pair(obj + 0xed, cpu->A);
    cpu->P &= ~CPU_P_C;
    cpu->_flag_C = cpu->_flag_V = 0;
    cache_nz(cpu, cpu->A);
    nz(cpu, cpu->A);
    return finish(cpu, 0x80b046);
}

/* $A2A3. A special AI kart still calls the generated $AD48. Recheck
 * each subsequent kart after that callback instead of abandoning the
 * whole update. Stop before a player, inactive kart or different state.
 * TXA at $A2C4 is the common continuation after a completed JSR. */
extern RecompReturn bank_80_AD48_M0X0(CpuState *);
static int wide_call(CpuState *cpu, uint32 site, RecompReturn (*callee)(CpuState *));

static bool grid_slot(const uint8 *r, unsigned x)
{
    unsigned status = word(r + x + 0x10);
    return status && status < 0x4000;
}

bool SmkGridReady(CpuState *cpu, RecompCompiledEntry entry)
{
    return ready(cpu, entry, true) && race_stack(cpu->S) && race_stack(cpu->S - 2) &&
           grid_slot(cpu->ram, 0x1700);
}

RACE_CODE RecompReturn SmkGrid(CpuState *cpu, RecompCompiledEntry entry)
{
    uint8 *r = cpu->ram;
    for (unsigned x = 0x1700; ; x -= 0x100) {
        cpu->X = x;
        cpu->A = word(r + x + 0x10);
        cache_nz(cpu, cpu->A);
        cpu->_flag_N = 0;
        cpu->_flag_Z = 1; /* BIT #$4000 */
        if (ordinary_opponent(r, x)) {
            put_pair(r + cpu->S - 1, 0xa2b3);
            cpu->S -= 2;
            cpu->host_return_valid = 1;
            SmkOpponent(cpu, entry);
        } else {
            cpu_trace_block(cpu, 0x80a2b1);
            int result = wide_call(cpu, 0x80a2b1, bank_80_AD48_M0X0);
            if (result >= 0) return (RecompReturn)result;
            if (cpu->X != x || cpu->ram != r || !ready(cpu, entry, true)) break;
        }
        if (x == 0x1100 || !grid_slot(r, x - 0x100)) break;
        cpu->P |= CPU_P_C;
        cpu->_flag_C = 1;
        cpu->_flag_V = 0;
    }
    return transfer(cpu, 0xa2c4, 0x80a2b4);
}

/* $8E60/$8E91 walk a rotating list of seven other karts. Keep changed
 * graphics and queue construction in their original subroutines. The
 * two views use different priorities, frame fields and queue limits. */
extern RecompReturn bank_80_8EED_M0X0(CpuState *);
extern RecompReturn bank_80_8F82_M0X0(CpuState *);
extern RecompReturn bank_80_8D83_M0X0(CpuState *);

bool SmkScanReady(CpuState *cpu, RecompCompiledEntry entry)
{
    return ready(cpu, entry, true) && race_stack(cpu->S) && word(cpu->ram + 0x4a) <= 0x60;
}

static int wide_call(CpuState *cpu, uint32 site, RecompReturn (*callee)(CpuState *))
{
    CpuReturnScope scope;
    uint16 s = sr_call_enter(cpu, &scope, site + 2, site + 3, cpu->S, 0, 0, NULL, site);
    RecompReturn result = callee(cpu);
    return sr_call_leave(cpu, &scope, result, s);
}

RACE_CODE RecompReturn SmkScan(CpuState *cpu, RecompCompiledEntry entry)
{
    bool second = entry.entry_pc24 == 0x808e91;
    uint8 *r = cpu->ram, *cursor = r + (second ? 0xe4e : 0xe4c);
    put(r + 0x1e, 0);
    unsigned phase = word(r + 0x38);
    bool seed = second ? (phase >= 2 || cpu->_flag_C) : !(phase & 1);
    cpu->_flag_C = phase & 1;
    for (;;) {
        uint32 site;
        if (seed) {
            cpu->A = second;
            nz(cpu, cpu->A);
            cache_nz(cpu, cpu->A);
            site = second ? 0x808e9b : 0x808e6a;
        } else {
            unsigned prior = word(cursor);
            unsigned slot = (prior + 1) & 7;
            if (slot == second) {
                prior = slot;
                slot++;
            }
            put(cursor, slot);
            cpu->A = slot;
            cache_nz(cpu, prior);
            if (second) cpu->_flag_C = slot >= 1;
            nz(cpu, slot - second);
            site = second ? 0x808ead : 0x808e79;
        }
        const uint8 *kart = r + 0x1000 + cpu->A * 256;
        if (sprite_cached(kart, second)) {
            put_pair(r + cpu->S - 1, site + 2);
            cpu->host_return_valid = 1;
            cached_sprite(cpu, kart, second);
        } else {
            int result = wide_call(cpu, site, second ? bank_80_8F82_M0X0 : bank_80_8EED_M0X0);
            if (result >= 0) return (RecompReturn)result;
        }
        if (seed) {
            seed = false;
            continue;
        }
        if (cpu->X >= (second ? 0x49 : 0x19)) break;
        cpu->A = word(r + 0x1e);
        cache_nz(cpu, cpu->A);
        if (cpu->A >= 7) break;
        cpu->_flag_C = 0;
    }
    unsigned limit = second ? 0x55 : 0x25;
    cpu->_flag_C = cpu->X >= limit;
    nz(cpu, cpu->X - limit);
    if (cpu->_flag_C) return finish(cpu, 0x808ec4);
    int result = wide_call(cpu, second ? 0x808ec1 : 0x808e8d, bank_80_8D83_M0X0);
    if (result >= 0) return (RecompReturn)result;
    return finish(cpu, second ? 0x808ec4 : 0x808e90);
}

/* $877B walks the same eight slots every update. Do the common motion
 * and unchanged-zone work under one entry guard. Keep both rare calls
 * at their own guest sites. A collision can change the coordinates used
 * for the zone check, and the final ranking pass sees all eight updates. */
extern RecompReturn bank_80_879A_M0X0(CpuState *);
extern RecompReturn bank_80_890D_M0X0(CpuState *);
extern RecompReturn bank_80_9D61_M0X0(CpuState *);

bool SmkKartsReady(CpuState *cpu, RecompCompiledEntry entry)
{
    return ready(cpu, entry, true) && race_stack(cpu->S) && race_stack(cpu->S - 2);
}

RACE_CODE RecompReturn SmkKarts(CpuState *cpu, RecompCompiledEntry entry)
{
    uint8 *r = cpu->ram;
    cpu->X = 0x1000;
    for (;;) {
        cpu->A = word(r + cpu->X + 0x10);
        if (cpu->A) {
            if (ordinary_move(cpu)) {
                put_pair(r + cpu->S - 1, 0x8785);
                cpu->S -= 2;
                cpu->host_return_valid = 1;
                SmkMove(cpu, entry);
            } else {
                cache_nz(cpu, cpu->A);
                nz(cpu, cpu->A);
                int result = wide_call(cpu, 0x808783, bank_80_879A_M0X0);
                if (result >= 0) return (RecompReturn)result;
            }
            if (same_zone(cpu)) {
                put_pair(r + cpu->S - 1, 0x8788);
                cpu->S -= 2;
                cpu->host_return_valid = 1;
                SmkZone(cpu, entry);
            } else {
                int result = wide_call(cpu, 0x808786, bank_80_890D_M0X0);
                if (result >= 0) return (RecompReturn)result;
            }
        }
        cpu->P &= ~CPU_P_C;
        cpu->_flag_V = 0;
        cpu->A = cpu->X + 0x100;
        cpu->_flag_C = cpu->A >= 0x1800;
        if (cpu->_flag_C) break;
        cpu->X = cpu->A;
    }
    cache_nz(cpu, cpu->X);
    nz(cpu, cpu->A - 0x1800);
    int result = wide_call(cpu, 0x808796, bank_80_9D61_M0X0);
    if (result >= 0) return (RecompReturn)result;
    return finish(cpu, 0x808799);
}

/* $801F saves all registers, runs one of the $8B12 split-screen handlers
 * and restores them before RTL. Only accept a normal long call. The other
 * table entries and any observable bus accesses keep the decoded path. */
static bool raster_phase(CpuState *cpu, uint16 s)
{
    if (s > 0x1ffc || (s < 0x1f40 && (s < 0x190 || s >= 0x200)) ||
        !video_ready(cpu) || g_snes_hardware_read_hook) return false;
    unsigned phase = cpu->ram[0xd0];
    return phase == 2 || phase == 4 || phase == 8 || phase == 10;
}

bool SmkRasterReady(CpuState *cpu, RecompCompiledEntry entry)
{
    return ready(cpu, entry, true) && g_cpu_return_scope &&
           g_cpu_return_scope->cpu == cpu && g_cpu_return_scope->frame_bytes == 3 &&
           g_cpu_return_scope->entry_stack == cpu->S && raster_phase(cpu, cpu->S);
}

/* The runner advances the beam by 64 master clocks on each $4212
 * read and sets bit 6 at 1024. Coalesce only reads before HBlank on
 * the same visible line. The final read still goes through the bus. */
static void raster_wait(CpuState *cpu)
{
    unsigned h = g_snes->hPos;
    if (!g_snes->inVblank && g_snes->vPos < 224 && h < 960) {
        unsigned skip = (1023 - h) >> 6;
        snes_setBeamPosition(g_snes, h + 64 * skip, g_snes->vPos);
        g_main_cpu_cycles_estimate += skip * RTL_HARDWARE_ACCESS_CYCLE_ESTIMATE;
    }
    while (!(cpu_read8(cpu, 0x80, 0x4212) & 0x40)) {}
}

/* Keep the original two writes per latch, including writes of zero. */
static void raster_scroll(CpuState *cpu, unsigned view)
{
    uint8 *r = cpu->ram;
    uint8 y = r[0xa4 + (view >> 1)] == 2 ? (view ? 0x60 : 0xb0)
                                 : cpu_read8(cpu, cpu->DB, 0x8775 + view);
    ppu_write(g_ppu, 0x10, y);
    ppu_write(g_ppu, 0x10, 0);
    static const uint8 reg[] = {0x0d, 0x0e, 0x1f, 0x20, 0x0f, 0x11, 0x12, 0x13, 0x14};
    for (unsigned i = 0; i < sizeof reg; ++i) {
        const uint8 *v = r + 0x4c + view + 6 * (i - (i > 4));
        ppu_write(g_ppu, reg[i], i == 4 ? 0 : v[0]);
        ppu_write(g_ppu, reg[i], i == 4 ? 0 : v[1]);
    }
    static const uint8 src[] = {0x6a, 0x6c, 0x6e, 0x70, 0x08, 0x4e, 0x7a};
    static const uint8 dst[] = {0x31, 0x32, 0x32, 0x32, 0x25, 0x2e, 0x30};
    for (unsigned i = 0; i < sizeof dst; ++i)
        ppu_write(g_ppu, dst[i], r[0x100 + (view != 0) + src[i]]);
    video_access(2 + 2 * sizeof reg + sizeof dst);
}

static void raster_oam(unsigned start)
{
    DmaChannel *ch = video_mode(0, 4);
    ch->aAdr = start;
    ch->aBank = 0;
    ch->size = 0x220;
    ppu_write(g_ppu, 2, 0);
    ppu_write(g_ppu, 3, 0);
    video_access(9);
    video_start();
}

RACE_CODE RecompReturn SmkRaster(CpuState *cpu, RecompCompiledEntry entry)
{
    uint8 *r = cpu->ram, *top = r + cpu->S;
    cpu_mirrors_to_p(cpu);
    CpuState saved = *cpu;
    top[0] = cpu->P;
    top[-1] = cpu->DB;
    put_pair(top - 3, cpu->A);
    put_pair(top - 5, cpu->X);
    put_pair(top - 7, cpu->Y);
    put_pair(top - 9, 0x8031);
    cpu->DB = 0x80;
    (void)cpu_read8(cpu, 0x80, 0x4211);
    switch (r[0xd0]) {
    case 2:
        raster_wait(cpu);
        cpu_write8(cpu, 0x80, 0x2100, 0x80);
        cpu_write8(cpu, 0x80, 0x2101, 10);
        cpu_write8(cpu, 0x80, 0x4209, 0x72);
        cpu_write8(cpu, 0x80, 0x211a, r[0xd6]);
        r[0xd0] = 4;
        if (r[0xfda]) {
            cpu_write8(cpu, 0x80, 0x2121, 0);
            cpu_write8(cpu, 0x80, 0x2122, r[0xfda]);
            cpu_write8(cpu, 0x80, 0x2122, r[0xfdb]);
        }
        raster_scroll(cpu, 4);
        put_pair(top - 11, 0x8b71);
        raster_oam(0x420);
        break;
    case 4:
        raster_wait(cpu);
        cpu_write8(cpu, 0x80, 0x2100, r[0x161]);
        r[0xd0] = 8;
        cpu_write8(cpu, 0x80, 0x4209, 0xd3);
        break;
    case 8:
        r[0xd0] = 10;
        cpu_write8(cpu, 0x80, 0x4209, 0xdb);
        --r[0xe8c];
        break;
    case 10:
        raster_wait(cpu);
        cpu_write8(cpu, 0x80, 0x2100, 0x80);
        cpu_write8(cpu, 0x80, 0x420c, 0);
        r[0xd0] = 2;
        cpu_write8(cpu, 0x80, 0x4209, 0x6b);
        put_pair(top - 11, 0x8bb8);
        raster_oam(0x200);
        put_pair(top - 11, 0x8bbb);
        cpu->S -= 12;
        SmkPalette(cpu, entry);
        break;
    }
    *cpu = saved;
    cpu->S += 3;
    cpu_trace_block(cpu, 0x808032);
    return RECOMP_RETURN_NORMAL;
}

/* The US IRQ vector contains only JSL $80801F and RTI. Materialize
 * both frames so the saved PB, interrupted PC and flags remain visible
 * in WRAM. An observed interrupt, nonstandard layout or other phase
 * still enters the generated vector with the original state intact. */
bool SmkRasterInterrupt(CpuState *cpu, uint32 vector, uint32 pc)
{
#if SNESRECOMP_TRACE || SNESRECOMP_TRACE_RECORDER || SNESRECOMP_WATCHDOG || \
    SNESRECOMP_COUNT_WATCHDOG_HEADERS || SNESRECOMP_BLOCK_TRACE_MODE != SNESRECOMP_BLOCK_TRACE_LATEST
    return false;
#endif
    if (vector != 0xff8a || cpu->emulation || cpu->_flag_I || cpu->m_flag ||
        cpu->x_flag || cpu->D || (cpu->DB & 0x7f) || !cpu->ram ||
        ((uintptr_t)cpu->ram & 1) || cpu->S >= 0x2000 ||
        sr_runner_event_enabled(SR_EVENT_MASK_INTERRUPT | SR_EVENT_MASK_MEMORY_WRITE |
                                SR_EVENT_MASK_REGISTER_ACCESS | SR_EVENT_MASK_EXECUTION_BLOCK |
                                SR_EVENT_MASK_DYNAMIC_DISPATCH | SR_EVENT_MASK_RECOMP_FUNCTION) ||
        !raster_phase(cpu, cpu->S - 7)) return false;
    cpu_mirrors_to_p(cpu);
    uint8 *stack = cpu->ram + cpu->S;
    stack[0] = cpu->PB;
    put_pair(stack - 2, pc);
    stack[-3] = cpu->P;
    stack[-4] = 0;
    put_pair(stack - 6, 0xff8d);
    cpu->S -= 7;
    cpu->_flag_I = 1;
    cpu->_flag_D = 0;
    SmkRaster(cpu, (RecompCompiledEntry){0x80801f, 0, 0});
    cpu->S += 4;
    cpu->P = stack[-3];
    cpu_p_to_mirrors(cpu);
    cpu_trace_block(cpu, 0xff8e);
    return true;
}

/* $F8F8 calls $F90A for each kart in the current order, then falls
 * through into it once more with X = 0. The last pass writes direct
 * page state even when the list is empty. */
bool SmkTimersReady(CpuState *cpu, RecompCompiledEntry entry)
{
    if (!ready(cpu, entry, true) || !race_stack(cpu->S)) return false;
    for (unsigned i = 0; i <= 8; ++i) {
        unsigned x = word(cpu->ram + 0x10e + i * 2);
        if (!x) return true;
        if (x < 0x1000 || x >= 0x1800 || (x & 255)) return false;
    }
    return false;
}

RACE_CODE RecompReturn SmkTimers(CpuState *cpu, RecompCompiledEntry entry)
{
    (void)entry;
    uint8 *r = cpu->ram;
    cpu->Y = 0x10e;
    for (;;) {
        cpu->X = word(r + cpu->Y);
        uint8 *obj = r + cpu->X;
        if (cpu->X) {
            put(obj + 0xae, word(obj + 0x68));
            put_pair(r + cpu->S - 1, 0xf903);
        }
        bool active = obj[0x5b] & 0x80;
        if (!active) {
            unsigned at = word(obj + 0x5e) ? 0x5e : 0x5c;
            uint16 count = word(obj + at);
            if (count) {
                put(obj + at, count - 1);
                active = true;
            }
        }
        uint16 old = word(obj + 0x10);
        cpu->A = active ? old | 0x4000 : old & 0xbfff;
        put(obj + 0x10, cpu->A);
        if (active) cpu->P |= CPU_P_C;
        if (!cpu->X) {
            cache_nz(cpu, old);
            cpu->_flag_C = active;
            nz(cpu, cpu->A);
            return finish(cpu, active ? 0x80f927 : 0x80f91c);
        }
        cpu->Y += 2;
    }
}

/* Bank $81 selects the per-view buffers before composing the two halves.
 * Read the actual descriptor through the ROM bus. */
bool SmkViewReady(CpuState *cpu, RecompCompiledEntry entry)
{
    return ready_bank(cpu, entry, true, 0x81) && cpu->DB == 0x81 &&
           cpu_read16(cpu, 0x81, entry.entry_pc24 == 0x8181c4 ? 0x81a8 : 0x81b6) ==
               (entry.entry_pc24 == 0x8181c4 ? 0 : 2);
}

RACE_CODE RecompReturn SmkView(CpuState *cpu, RecompCompiledEntry entry)
{
    uint8 *r = cpu->ram;
    unsigned view = entry.entry_pc24 == 0x8181c4 ? 0 : 2;
    cpu->Y = view ? 0x81b6 : 0x81a8;
    put(r + 0xb8, view);
    put(r + 0x1ef8 + view, 0);
    put(r + 0xfe0, word(r + 0xc8 + view));
    static const uint16 offsets[] = {0xce, 0xcc, 0xba, 0xfe2, 0xfe4, 0xfdc};
    for (unsigned i = 0; i < 6; ++i) {
        uint16 value = cpu_read16(cpu, cpu->DB, cpu->Y + 2 + 2 * i);
        put(r + offsets[i], value);
        if (i == 2) cpu->X = value;
        if (i == 5) cpu->A = value;
    }
    nz(cpu, cpu->A);
    cache_nz(cpu, cpu->A);
    return finish(cpu, view ? 0x8181c9 : 0x8181cc);
}

/* $8200 propagates a zero byte through an overlapping MVN into OAM's
 * high table. Both standard layouts stay in low WRAM, clear of PHB. */
static bool display_stack(unsigned s)
{
    return (s >= 0x190 && s < 0x200) || (s >= 0x1f40 && s < 0x1ffe);
}

bool SmkLayoutReady(CpuState *cpu, RecompCompiledEntry entry)
{
    if (!ready_bank(cpu, entry, true, 0x81) || !display_stack(cpu->S)) return false;
    const uint8 *r = cpu->ram;
    unsigned base = word(r + 0xce), high = word(r + 0xcc);
    return (base == 0x200 && high == 0x3e0) || (base == 0x420 && high == 0x5de);
}

RecompReturn SmkLayout(CpuState *cpu, RecompCompiledEntry entry)
{
    uint8 *r = cpu->ram;
    unsigned base = word(r + 0xce), cursor = base + 0x70;
    put(r + 0x3c, cursor);
    unsigned start = (cursor >> 4) + word(r + 0xcc);
    unsigned end = base + 0x21c;
    memset(r + start, 0, end + 2 - start);
    r[cpu->S] = cpu->DB;
    cpu->A = 0xffff;
    cpu->X = end + 1;
    cpu->Y = end + 2;
    cpu->P &= ~CPU_P_C;
    cpu->_flag_C = 1;
    cpu->_flag_V = 0;
    nz(cpu, cpu->DB << 8);
    cache_nz(cpu, cpu->DB << 8);
    return finish(cpu, entry.entry_pc24);
}

/* $8179 hides four unused sprite coordinates at a time. A difference
 * of 1..15 would underflow the original counter, so leave it decoded. */
bool SmkHideReady(CpuState *cpu, RecompCompiledEntry entry)
{
    if (!ready_bank(cpu, entry, true, 0x81) || !display_stack(cpu->S)) return false;
    const uint8 *r = cpu->ram;
    unsigned view = word(r + 0xb8), pos = word(r + 0x3c);
    if ((view != 0 && view != 2) || pos < 0x200 || pos > 0x620 || (pos & 1)) return false;
    unsigned prev = word(r + 0x1ef0 + view);
    return prev <= pos || (prev <= 0x620 && prev - pos >= 16);
}

RecompReturn SmkHide(CpuState *cpu, RecompCompiledEntry entry)
{
    (void)entry;
    uint8 *r = cpu->ram;
    cpu->X = word(r + 0xb8);
    cpu->A = word(r + 0x3c);
    unsigned prev = word(r + 0x1ef0 + cpu->X);
    cpu->_flag_C = prev >= cpu->A;
    cpu->_flag_V = 0;
    cpu->P |= CPU_P_C;
    if (prev > cpu->A) {
        unsigned count = (prev - cpu->A) >> 4;
        for (unsigned i = 0; i < 4 * count; ++i)
            put(r + cpu->A + 4 * i, 0xe0e0);
        cpu->Y = 0;
        cpu->_flag_C = 0;
        cpu->P &= ~CPU_P_C;
    }
    put(r + 0x1ef0 + cpu->X, cpu->A);
    nz(cpu, cpu->A);
    cache_nz(cpu, cpu->A);
    return finish(cpu, 0x8181a0);
}

/* Four display lists use the same ordered walk. The game only exchanges
 * the first inverted pair. Preserve that one step, including equal depths
 * and the different link offsets used by the second kart view. */
typedef struct {
    unsigned head, links, depth;
    bool scratch;
} DepthList;

static inline DepthList depth_list(const uint8 *r, uint32 pc)
{
    switch (pc) {
    case 0x8182e1: return (DepthList){0xc0, 0, 6, true};
    case 0x8182cf: return (DepthList){0xc4, 0, 14, false};
    case 0x818328: return (DepthList){0xb4, 8, (r[0xcb] & 0x40) ? 0x34 : 14, false};
    default: return (r[0xc9] & 0x40) ? (DepthList){0xb0, 0, 0x2e, false}
                                    : (DepthList){0xb0, 0, 6, true};
    }
}

bool SmkDepthReady(CpuState *cpu, RecompCompiledEntry entry)
{
    if (!ready_bank(cpu, entry, true, 0x81) || !display_stack(cpu->S)) return false;
    const uint8 *r = cpu->ram;
    DepthList list = depth_list(r, entry.entry_pc24);
    unsigned prev = list.head, x = word(r + list.head + list.links + 2);
    for (unsigned i = 0; i < 64; ++i) {
        if (x != list.head && (!object_ok(x) || x < 0x200)) return false;
        if (x != list.head && word(r + x + list.links) != prev) return false;
        unsigned next = word(r + x + list.links + 2);
        if (next == list.head) return true;
        if (!object_ok(next) || next < 0x200) return false;
        if (word(r + x + list.depth) < word(r + next + list.depth)) {
            unsigned tail = word(r + next + list.links + 2);
            /* Four-byte link pairs must not overlap during the six
             * stores of the swap. Adjacent words can alias otherwise. */
            return x != list.head && !((prev | x | next | tail) & 3) &&
                   x != tail && next != prev && (prev != tail || prev == list.head) &&
                   word(r + next + list.links) == x &&
                   (tail == list.head || (tail >= 0x200 && object_ok(tail))) &&
                   word(r + tail + list.links) == next;
        }
        prev = x;
        x = next;
    }
    return false;
}

RACE_CODE RecompReturn SmkDepth(CpuState *cpu, RecompCompiledEntry entry)
{
    uint8 *r = cpu->ram;
    DepthList list = depth_list(r, entry.entry_pc24);
    uint8 *links = r + list.links;
    if (list.scratch) put(r, list.head);
    if (entry.entry_pc24 == 0x8182e8) cpu->_flag_V = !list.scratch;
    if (entry.entry_pc24 == 0x818328) cpu->_flag_V = list.depth == 0x34;
    unsigned x = word(links + list.head + 2);
    for (;;) {
        unsigned y = word(links + x + 2);
        if (y == list.head) {
            cpu->X = x;
            cpu->Y = y;
            cpu->_flag_C = 1;
            nz(cpu, 0);
            cache_nz(cpu, y);
            break;
        }
        cpu->A = word(r + x + list.depth);
        if (cpu->A < word(r + y + list.depth)) {
            unsigned tail = word(links + y + 2);
            unsigned prev = word(links + x);
            put(links + tail, x);
            put(links + x + 2, tail);
            put(links + y + 2, x);
            put(links + x, y);
            put(links + y, prev);
            put(links + prev + 2, y);
            cpu->X = cpu->A = prev;
            cpu->Y = y;
            cpu->_flag_C = 0;
            nz(cpu, cpu->X);
            cache_nz(cpu, cpu->X);
            break;
        }
        x = y;
    }
    return finish(cpu, list.links ? 0x818353 : 0x818317);
}

/* $9751 and $96E3. Reject real contacts before writing anything. The
 * original tests compare 16-bit wrapped coordinate differences with
 * [-4, 3]. A negative status selects a different contact routine, but
 * both share the same horizontal and vertical early exits. */
static inline unsigned pair_distance(const uint8 *r, unsigned x, unsigned y)
{
    if ((word(r + x + 0x12) | word(r + y + 0x12)) & 0x8000) return 0x9774;
    unsigned d = word(r + y + 6);
    return d < 0x8000 && d >= word(r + 0x1f14) ? 0x9768 : 0;
}

static inline uint16 delta_axis(const uint8 *a, const uint8 *b, unsigned offset)
{
    return word(b + offset) - word(a + offset);
}

static inline bool separated(const uint8 *a, const uint8 *b)
{
    return (uint16)(delta_axis(a, b, 0x18) + 4) >= 8 ||
           (uint16)(delta_axis(a, b, 0x1c) + 4) >= 8;
}

static inline uint16 separated_distance(CpuState *cpu, const uint8 *a, const uint8 *b)
{
    uint16 delta = delta_axis(a, b, 0x18);
    if ((uint16)(delta + 4) < 8) delta = delta_axis(a, b, 0x1c);
    cpu->P &= ~CPU_P_C;
    return add(cpu, delta, 4, 0);
}

bool SmkPairsReady(CpuState *cpu, RecompCompiledEntry entry)
{
    if (!ready_bank(cpu, entry, true, 0x81) || !display_stack(cpu->S)) return false;
    const uint8 *r = cpu->ram;
    unsigned x = word(r + 0xb2);
    for (unsigned i = 0; i <= 8; ++i) {
        if (x != 0xb0 && (!object_ok(x) || x < 0x200)) return false;
        unsigned y = word(r + x + 2);
        if (y == 0xb0) return true;
        if (!object_ok(y) || y < 0x200) return false;
        if (pair_distance(r, x, y) && !separated(r + x, r + y)) return false;
        x = y;
    }
    return false;
}

RACE_CODE RecompReturn SmkPairs(CpuState *cpu, RecompCompiledEntry entry)
{
    (void)entry;
    uint8 *r = cpu->ram;
    unsigned x = word(r + 0xb2);
    for (;;) {
        unsigned y = word(r + x + 2);
        if (y == 0xb0) break;
        unsigned ret = pair_distance(r, x, y);
        if (ret) {
            put_pair(r + cpu->S - 1, ret);
            cpu->A = separated_distance(cpu, r + x, r + y);
        } else cpu->A = word(r + y + 6);
        x = y;
    }
    cpu->X = x;
    cpu->Y = 0xb0;
    cpu->_flag_C = 1;
    nz(cpu, 0);
    cache_nz(cpu, cpu->Y);
    return finish(cpu, 0x819771);
}

bool SmkNearbyReady(CpuState *cpu, RecompCompiledEntry entry)
{
    if (!ready_bank(cpu, entry, true, 0x81) || !display_stack(cpu->S)) return false;
    const uint8 *r = cpu->ram;
    if (!word(r + 0xd28)) return true;
    for (unsigned i = 0x1da0; i < 0x1e00; i += 2) {
        unsigned y = word(r + i);
        if (!y) return true;
        if (y < 0x200 || !object_ok(y)) return false;
        if ((uint16)(word(r + y + 6) - 0xe0) < 0x40 &&
            !separated(r + 0x1000, r + y)) return false;
    }
    return false;
}

RACE_CODE RecompReturn SmkNearby(CpuState *cpu, RecompCompiledEntry entry)
{
    (void)entry;
    uint8 *r = cpu->ram;
    put(r + 4, 0);
    put(r + 0xe, cpu->X = 0x1000);
    put(r + 0xc, cpu->Y = 6);
    if (word(r + 0xd28)) {
        for (cpu->X = 0x1da0; word(r + cpu->X); cpu->X += 2) {
            cpu->Y = word(r + cpu->X);
            unsigned d = word(r + cpu->Y + 6);
            cpu->P |= CPU_P_C;
            cpu->_flag_V = d >= 0x8000 && d < 0x80e0;
            if ((uint16)(d - 0xe0) < 0x40) {
                put_pair(r + cpu->S - 1, cpu->X);
                put_pair(r + cpu->S - 3, 0x9710);
                separated_distance(cpu, r + 0x1000, r + cpu->Y);
            }
            cpu->_flag_C = 1;
        }
    }
    cpu->A = 0;
    nz(cpu, 0);
    cache_nz(cpu, 0);
    return finish(cpu, 0x819718);
}

/* $F64E builds up to four paired tile transfers. Select fresh descriptors
 * every frame, including the offset carry on the optional second field. */
bool SmkTilePlanReady(CpuState *cpu, RecompCompiledEntry entry)
{
    if (!ready(cpu, entry, true) || !display_stack(cpu->S)) return false;
    const uint8 *r = cpu->ram;
    if (word(r + 0xdfc)) return true;
    unsigned last = word(r + 0xdf8);
    if (last > 6 || (last & 1)) return false;
    for (unsigned x = 0; x <= last; x += 2) {
        unsigned index = (x << 2) + ((r[0x38] & 3) << 1);
        unsigned obj = cpu_read16(cpu, cpu->DB, 0xf62e + index);
        if (obj < 0x1000 || obj >= 0x1f00 || (obj & 1) || word(r + obj + 4) >= 0x680)
            return false;
    }
    return true;
}

RACE_CODE RecompReturn SmkTilePlan(CpuState *cpu, RecompCompiledEntry entry)
{
    (void)entry;
    uint8 *r = cpu->ram;
    cpu->A = word(r + 0xdfc);
    if (!cpu->A) {
        unsigned phase = (r[0x38] & 3) << 1;
        put(r + 2, phase);
        for (int x = word(r + 0xdf8); x >= 0; x -= 2) {
            unsigned index = (x << 2) + phase;
            put_pair(r + cpu->S - 1, x);
            put(r + 0xdf0 + x, cpu_read16(cpu, cpu->DB, 0xf60e + index));
            uint8 *obj = r + cpu_read16(cpu, cpu->DB, 0xf62e + index);
            unsigned tile = word(obj + 4);
            put(obj, tile);
            cpu->Y = add(cpu, tile * 2, 0xf2a7, 0);
            unsigned source = word(obj + 8);
            if (source) source = add(cpu, source, cpu_read16(cpu, cpu->DB, cpu->Y + 2), cpu->_flag_C);
            put(r + 0xde8 + x, source);
            cpu->A = cpu_read16(cpu, cpu->DB, cpu->Y);
            put(r + 0xde0 + x, cpu->A);
        }
        cpu->X = 0xfffe;
        nz(cpu, cpu->X);
        cache_nz(cpu, cpu->A);
    } else {
        nz(cpu, cpu->A);
        cache_nz(cpu, cpu->A);
    }
    return finish(cpu, 0x80f68c);
}

/* $F68D still performs both DMAs with the original increment mode and
 * channel state. A zero source skips a slot, a zero size is not a no-op. */
bool SmkTileDmaReady(CpuState *cpu, RecompCompiledEntry entry)
{
    if (!ready(cpu, entry, true) || !video_ready(cpu)) return false;
    const uint8 *r = cpu->ram;
    if (word(r + 0xdfc)) return true;
    unsigned last = r[0xdf8];
    if (last > 6 || (last & 1)) return false;
    for (unsigned x = 0; x <= last; x += 2)
        if (word(r + 0xde8 + x) && !r[0xde0 + x]) return false;
    return true;
}

RACE_CODE RecompReturn SmkTileDma(CpuState *cpu, RecompCompiledEntry entry)
{
    (void)entry;
    uint8 *r = cpu->ram;
    cpu->A = word(r + 0xdfc);
    if (cpu->A) {
        nz(cpu, cpu->A);
        cache_nz(cpu, cpu->A);
    } else {
        ppu_write(g_ppu, 0x15, 0x80);
        DmaChannel *ch = video_mode(1, 0x18);
        ch->aBank = 0x7f;
        ch->size = 0;
        video_access(4);
        cpu->Y = 0x7f;
        for (int x = r[0xdf8]; x >= 0; x -= 2) {
            cpu->A = word(r + 0xde8 + x);
            if (!cpu->A) continue;
            ch->aAdr = cpu->A;
            video_access(1);
            cpu->A = word(r + 0xdf0 + x);
            cpu->Y = 1;
            for (unsigned i = 0; i < 2; ++i) {
                if (i) cpu->A |= 0x100;
                ch->size = r[0xde0 + x];
                ppu_write(g_ppu, 0x16, (uint8)cpu->A);
                ppu_write(g_ppu, 0x17, cpu->A >> 8);
                video_access(2);
                video_start();
            }
        }
        cpu->X = 0xfe;
        nz(cpu, 0xfe00);
        cpu_mirrors_to_p(cpu);
    }
    return finish(cpu, 0x80f6da);
}

/* $BC1C..$BDC7. The sprite descriptors supply tile attributes and
 * signed coordinate deltas. Read the original tables even for mirrored
 * pieces. The high OAM byte packs the four ninth X bits in reverse
 * rotation order. The single-piece path writes a word at $FFFF,Y. */
static inline unsigned icon_offset(unsigned attr)
{
    return attr & 0x4000 ? 8 : attr & 0x8000 ? 10 : 2;
}

static inline bool icon_table(unsigned p)
{
    return (p >= 0x100 && p <= 0x1ff0) || (p >= 0x8000 && p <= 0xfff0);
}

bool SmkIconReady(CpuState *cpu, RecompCompiledEntry entry)
{
    if (!ready(cpu, entry, true) || !icon_table(cpu->X)) return false;
    const uint8 *r = cpu->ram;
    unsigned x = word(r + 0x3c), high = word(r + 0xcc);
    if ((x & 15) || x < 0x200 || x > 0x610 || high < 0x100 || high > 0x1f00) return false;
    if (entry.entry_pc24 >= 0x80bd56) return true;
    return icon_table(cpu_read16(cpu, cpu->DB, cpu->X + 4)) &&
           icon_table(cpu_read16(cpu, cpu->DB, cpu->X + icon_offset(word(r + 0x1a))));
}

RACE_CODE RecompReturn SmkIcon(CpuState *cpu, RecompCompiledEntry entry)
{
    uint8 *r = cpu->ram;
    uint16 pc = entry.entry_pc24, cursor = word(r + 0x3c), attr = word(r + 0x1a);
    unsigned high = word(r + 0xcc) + (cursor >> 4);
    uint8 *out = r + cursor;
    if (pc >= 0xbd56) {
        if (pc == 0xbd5e || pc == 0xbd76)
            put(r + 0x1e, word(r + 0x1e) + cpu_read16(cpu, cpu->DB, cpu->X + 4));
        cpu->Y = pc == 0xbd56 ? 0xbd52 : pc <= 0xbd66 ? 0xbd4e : pc == 0xbd6e ? 0xbd4a : 0xbd46;
        put_pair(r + 0x0b, pc <= 0xbd66 ? 3 : 1);
        put(out + 2, cpu_read16(cpu, cpu->DB, cpu->X + 2) ^ attr);
        unsigned x = word(r + 0x1c) + cpu_read16(cpu, cpu->DB, cpu->Y);
        out[0] = x;
        r[0x0b] ^= (x >> 8) & 1;
        out[1] = word(r + 0x1e) + cpu_read16(cpu, cpu->DB, cpu->Y + 2);
        out[5] = out[9] = out[13] = 0xe0;
        cpu->X = cursor;
        cpu->Y = high + 1;
        put(r + 0x3c, cursor + 16);
        cpu->A = r[0x0b];
        put_pair(r + high, cpu->A);
        cpu->_flag_V = cpu->_flag_C = 0;
        nz(cpu, cpu->A);
        cpu_mirrors_to_p(cpu);
        return finish(cpu, pc == 0xbd76 ? entry.entry_pc24 : 0x80bd84);
    }

    unsigned count = pc == 0xbc1c ? 2 : 4;
    if (pc != 0xbc86)
        put(r + 0x1e, word(r + 0x1e) + cpu_read16(cpu, cpu->DB, cpu->X + 6));
    put_pair(r + 0x0b, pc == 0xbc1c || pc == 0xbc8b ? 0 : 0xaa);
    unsigned tiles = cpu_read16(cpu, cpu->DB, cpu->X + 4);
    put(r + 4, tiles);
    unsigned coords = cpu_read16(cpu, cpu->DB, cpu->X + icon_offset(attr));
    put(r, 0);
    unsigned mask = 0;
    for (unsigned i = 0; i < count * 4; i += 4) {
        put_pair(out + i + 1, word(r + 0x1e) + cpu_read16(cpu, cpu->DB, coords + i));
        unsigned x = word(r + 0x1c) + cpu_read16(cpu, cpu->DB, coords + i + 2);
        out[i] = x;
        mask = mask * 2 + ((x >> 8) & 1);
    }
    if (count == 2) {
        mask <<= 2;
        out[9] = out[13] = 0xe0;
    }
    put(r, mask);
    for (int i = count - 1; i >= 0; --i)
        put(out + i * 4 + 2, cpu_read16(cpu, cpu->DB, tiles + 2 * i) ^ attr);
    put(r + 0x3c, cursor + 16);
    cpu->X = high;
    cpu->Y = mask;
    r[high] = cpu_read8(cpu, cpu->DB, 0xbbff + mask) | r[0x0b];
    cpu->A = (high & 0xff00) | r[high];
    cpu->_flag_V = cpu->_flag_C = 0;
    cpu->_flag_N = r[high] >> 7;
    cpu->_flag_Z = !r[high];
    cpu_mirrors_to_p(cpu);
    return finish(cpu, count == 2 ? 0x80bd1c : 0x80bcab);
}

/* $8ABB. Reuse the IRQ's scroll and color register sequence for the
 * first view. Changing the HDMA layout at $8AE9 is a separate path. */
bool SmkPrimaryReady(CpuState *cpu, RecompCompiledEntry entry)
{
    return ready(cpu, entry, true) && display_stack(cpu->S) && video_ready(cpu) &&
           cpu->ram[0x172] != 4;
}

RecompReturn SmkPrimary(CpuState *cpu, RecompCompiledEntry entry)
{
    (void)entry;
    uint8 *r = cpu->ram;
    ppu_write(g_ppu, 1, 2);
    cpu->_flag_C = r[0xa4] >= 2;
    cpu_write8(cpu, cpu->DB, 0x420c, 0xfe);
    ppu_write(g_ppu, 0x1a, r[0xd4]);
    video_access(2);
    if (r[0xfd8]) {
        ppu_write(g_ppu, 0x21, 0);
        ppu_write(g_ppu, 0x22, r[0xfd8]);
        ppu_write(g_ppu, 0x22, r[0xfd9]);
        video_access(3);
    }
    put_pair(r + cpu->S - 1, 0x8ae5);
    raster_scroll(cpu, 0);
    cpu->X = 0;
    cpu->Y &= 0xff;
    cpu->A = (cpu->A & 0xff00) | r[0x17a];
    cpu->_flag_N = r[0x17a] >> 7;
    cpu->_flag_Z = !r[0x17a];
    cpu_mirrors_to_p(cpu);
    return finish(cpu, 0x808ae6);
}

/* These two JSLs only access WRAM and hardware through DB. A caller
 * in bank $80 can legitimately retain its data bank. */
static bool video_call(CpuState *cpu, RecompCompiledEntry entry)
{
    return !(cpu->DB & 0x7e) && ready_in_bank(cpu, entry, true, 0x81) &&
           display_stack(cpu->S) && cpu->S <= 0x1ffc && video_ready(cpu) &&
           g_cpu_return_scope && g_cpu_return_scope->cpu == cpu &&
           g_cpu_return_scope->frame_bytes == 3 && g_cpu_return_scope->entry_stack == cpu->S;
}

/* $81:BA4A. The two HUD slots alternate. An external source bank
 * adds four copies of the blank tile before the main transfer. */
bool SmkHudTilesReady(CpuState *cpu, RecompCompiledEntry entry)
{
    if (!video_call(cpu, entry)) return false;
    const uint8 *r = cpu->ram;
    unsigned slot = r[0x34] & 1 ? 0 : 2;
    unsigned bank = r[0xd04 + slot], addr = word(r + 0xd00 + slot);
    if (bank == 0x7e || bank == 0x7f) return true;
    return addr <= 0xff80 && (addr >= 0x8000 || ((bank & 0x40) == 0 && addr <= 0x1f80));
}

RecompReturn SmkHudTiles(CpuState *cpu, RecompCompiledEntry entry)
{
    (void)entry;
    uint8 *r = cpu->ram;
    unsigned slot = r[0x34] & 1 ? 0 : 2;
    uint8 bank = r[0xd04 + slot];
    ppu_write(g_ppu, 0x15, 0x80);
    DmaChannel *ch = video_mode(1, 0x18);
    ch->aAdr = word(r + 0xd00 + slot);
    video_access(3);
    if (bank) {
        put_pair(r + cpu->S - 1, slot ? 0xba94 : 0xba6c);
        cpu_write16(cpu, cpu->DB, 0x2116, slot ? 0x7b92 : 0x7b12);
        for (unsigned i = 0; i < 4; ++i) cpu_write16(cpu, cpu->DB, 0x2118, 0x3ccf);
    }
    ch->aBank = bank;
    ch->size = cpu->X = 0x80;
    video_access(2);
    cpu->Y = slot ? 0x7ba0 : 0x7b20;
    cpu_write16(cpu, cpu->DB, 0x2116, cpu->Y);
    video_start();
    cpu->A = (cpu->A & 0xff00) | 1;
    cpu->_flag_C = !slot;
    cpu->_flag_N = cpu->_flag_Z = 0;
    cpu_mirrors_to_p(cpu);
    cpu->S += 3;
    cpu_trace_block(cpu, slot ? 0x81ba95 : 0x81ba6d);
    return RECOMP_RETURN_NORMAL;
}

/* $81:BAC9. Use the HUD's own tile table and leave the hardware
 * dividend, quotient and remainder visible to subsequent instructions. */
bool SmkHudDigitsReady(CpuState *cpu, RecompCompiledEntry entry)
{
    if (!ready_bank(cpu, entry, true, 0x81) || !video_ready(cpu) ||
        g_snes_hardware_read_hook || cpu->DB != 0x81) return false;
    const uint8 *r = cpu->ram;
    unsigned y = word(r + 0xb8), x = word(r + 0xce);
    return (y == 0 || y == 2) && (x == 0x200 || x == 0x420) &&
           word(r + 0x154 + y) <= 10 && r[0xe00 + y] <= 99;
}

RecompReturn SmkHudDigits(CpuState *cpu, RecompCompiledEntry entry)
{
    (void)entry;
    uint8 *r = cpu->ram;
    unsigned y = word(r + 0xb8), view = word(r + 0xce);
    unsigned rank = word(r + 0x154 + y), count = r[0xe00 + y];
    r[view + 0x4e] = cpu_read8(cpu, cpu->DB, 0xbabf + (rank ? rank - 1 : 0));
    g_snes->divideA = count;
    g_snes->divideResult = count / 10;
    g_snes->multiplyResult = count % 10;
    video_access(5);
    r[view + 0x5b] = r[view + 0x5f] = !count && (r[0x38] & 8) ? 0x2a : 0x28;
    r[view + 0x5a] = cpu_read8(cpu, cpu->DB, 0xbabf + count / 10);
    uint8 last = cpu_read8(cpu, cpu->DB, 0xbabf + count % 10);
    r[view + 0x5e] = last;
    cpu->A = (cpu->A & 0xff00) | last;
    cpu->X = count % 10;
    cpu->Y = view;
    cpu->_flag_N = last >> 7;
    cpu->_flag_Z = !last;
    cpu_mirrors_to_p(cpu);
    return finish(cpu, 0x81bafa);
}

/* $81:B964. Convert the three packed BCD bytes to two sets of tiles.
 * Leave the alternative lap-time source to the decoded routine. */
bool SmkClockReady(CpuState *cpu, RecompCompiledEntry entry)
{
    if (!ready_bank(cpu, entry, true, 0x81) || !display_stack(cpu->S) ||
        cpu->DB != 0x81) return false;
    const uint8 *r = cpu->ram;
    unsigned kart = word(r + 0xc8), src = word(r + 0xf86);
    return kart >= 0x1000 && object_ok(kart) && (!(r[kart + 0x10] & 0x20) || !word(r + 0xd56)) &&
           src >= 0x103 && src < 0x2000;
}

RecompReturn SmkClock(CpuState *cpu, RecompCompiledEntry entry)
{
    (void)entry;
    uint8 *r = cpu->ram;
    if (r[word(r + 0xc8) + 0x10] & 0x20) put(r + 0xd56, 0x8000);
    unsigned base = cpu_read16(cpu, cpu->DB, 0xb923);
    unsigned src = word(r + 0xf86);
    uint8 b = 0;
    for (unsigned i = 0; i < 3; ++i) {
        static const uint16 ret[] = {0xb99b, 0xb9a0, 0xb9a4};
        put_pair(r + cpu->S - 1, ret[i]);
        b = r[src];
        uint8 *digits = r + base + 6 * i;
        digits[0x2c] = 0x80 | (b >> 4);
        digits[0x6c] = 0x90 | (b >> 4);
        digits[0x2e] = 0x80 | (r[src] & 15);
        digits[0x6e] = 0x90 | (r[src] & 15);
        if (i < 2) src -= 2 - i;
    }
    cpu->A = r[base + 0x7a] | (word(r + word(r + 0xc8) + 0x10) & 0x20 ? 0x8000 : 0);
    cpu->X = base + 18;
    cpu->Y = src;
    cpu->_flag_C = (b >> 3) & 1;
    nz(cpu, cpu->X);
    cpu_mirrors_to_p(cpu);
    return finish(cpu, 0x81b9a5);
}

/* $81:FA61. The indexed calls select the angle-dependent perspective
 * or a fixed set of four HDMA source addresses for each viewport.
 * Keep the hardware multiply result and the high byte of the word
 * write to $4203, which also writes the low byte of $4204. */
bool SmkPerspectiveReady(CpuState *cpu, RecompCompiledEntry entry)
{
    return video_call(cpu, entry) && !g_snes_hardware_read_hook &&
           !(word(cpu->ram + 0xa4) & ~6u) && !(word(cpu->ram + 0xa6) & ~6u);
}

static inline unsigned fold_angle(uint8 a)
{
    return a & 0x80 ? 255 - a : a;
}

RecompReturn SmkPerspective(CpuState *cpu, RecompCompiledEntry entry)
{
    (void)entry;
    uint8 *r = cpu->ram;
    for (unsigned i = 0; i < 2; ++i) {
        uint8 *table = r + 0x644 + 6 * i;
        put_pair(r + cpu->S - 1, i ? 0xfa6a : 0xfa65);
        if (word(r + 0xa4 + i * 2) == 6) {
            cpu->X = 4 + 6 * i;
            for (unsigned j = 0; j < 4; ++j) {
                cpu->A = 0x3c80 + j * 0xe0;
                put_pair(table + j * 13, cpu->A);
            }
            cache_nz(cpu, cpu->A);
            nz(cpu, cpu->A);
            continue;
        }
        put(r + 0x90, 0x4000);
        put(r + 0x46, 0xa000);
        uint8 angle = r[0x95 + i * 2];
        cpu->P = (cpu->P & ~(CPU_P_C | CPU_P_V)) |
                 (angle >= 64 && angle < 128 ? CPU_P_V : 0);
        unsigned product = fold_angle(angle) * 192;
        cpu->X = fold_angle(angle + 64);
        cpu->Y = fold_angle(angle - 64);
        g_snes->multiplyA = 192;
        g_snes->multiplyResult = 192 * cpu->X;
        g_snes->divideA &= 0xff00;
        video_access(7);
        put_pair(r + cpu->S - 3, product);
        put(table, product + 0x4000);
        put_pair(table + 39, product + 0xa000);
        put(table + 26, 192 * cpu->Y + 0x4000);
        cpu->A = add(cpu, g_snes->multiplyResult, 0xa000, 0);
        put_pair(table + 13, cpu->A);
        nz(cpu, cpu->A);
        cache_nz(cpu, g_snes->multiplyResult);
    }
    cpu->S += 3;
    cpu_trace_block(cpu, 0x81fa6b);
    return RECOMP_RETURN_NORMAL;
}

/* A visible object follows an indirect chain. The next descriptor may
 * live in WRAM, so inspect it only after the preceding scratch writes.
 * Never speculate through an IO port or across a bank boundary. */
static inline bool shape_table(unsigned p)
{
    return (p >= 0x100 && p <= 0x1fc0) || (p >= 0x8000 && p <= 0xffc0);
}

static bool shape_supported(CpuState *cpu, uint16 pc)
{
    const uint8 *r = cpu->ram;
    if (!shape_table(cpu->X)) return false;
    if (pc == 0xc2e5) return true;
    if (pc == 0xccd2) return !(word(r + 0xb8) & ~2u);
    unsigned obj = word(r + 0xb4);
    if (pc != 0xc309 && (obj < 0x1000 || obj > 0x1e00 || (obj & 1) ||
        !display_stack(cpu->S) || (pc == 0xc45e && (r[obj + 0x6d] & 0x80)))) return false;
    unsigned table = cpu_read16(cpu, cpu->DB, cpu->X + (pc == 0xc309 ? 2 : 4));
    if (!shape_table(table)) return false;
    for (unsigned i = 0; i <= 20; i += 2) {
        if (word(r + 0x18) < cpu_read16(cpu, cpu->DB, table + i)) continue;
        if (pc == 0xc309 || pc == 0xc3c4) return true;
        /* A zero frame can advance the separate spin animation at
         * $C546. Let the original perform the complete operation. */
        uint16 angle = word(r + obj + 0x2a) - word(r + 0x94);
        return i || word(r + obj + 0x84) || (angle >= 0x800 && angle < 0xf800);
    }
    return false;
}

bool SmkShapeReady(CpuState *cpu, RecompCompiledEntry entry)
{
    return ready(cpu, entry, true) && shape_supported(cpu, entry.entry_pc24);
}

static inline bool shape_pc(unsigned pc)
{
    return pc == 0xc2e5 || pc == 0xccd2 || pc == 0xc309 || pc == 0xc3c4 || pc == 0xc45e;
}

/* $C3C4, $C45E and rear-view $C5DF share a distance ladder. Signed facing is reduced
 * to the frame index, with the mirror bit carried through the rotate.
 * $C344 selects the sprite from the previous orientation at $BA or $BC. */
static void orient(CpuState *cpu, unsigned rank, uint16 pc)
{
    bool driver = pc == 0xc45e, rear = pc == 0xc5df;
    uint8 *r = cpu->ram, *obj = r + word(r + 0xb4);
    unsigned effect = word(obj + 0x84);
    if (effect) {
        put_pair(r + cpu->S - 1, driver ? 0xc47b : 0xc3e1);
        rank += (effect < 0x40 || (effect >= 0x400 && effect < 0x8000)) && (effect & 8) ? 4 : 8;
    }
    if (driver && word(obj + 0x8e)) r[0x1b] |= 0x20;
    uint16 angle = word(obj + 0x2a) - word(r + (rear ? 0x96 : 0x94));
    unsigned sector = ((angle & 0x7800) ^ (angle & 0x8000 ? 0x7900 : 0)) >> 8;
    unsigned frame = (sector >> 2) | (sector & 1) << 15;
    frame += cpu_read16(cpu, cpu->DB, 0xc3a0 + rank);
    if (!(frame & 0x7fff)) {
        unsigned anim = word(obj + 0x88);
        put_pair(r + cpu->S - 1, rear ? 0xc61e : 0xc403);
        frame = 0;
        if ((anim & 0x80e0) == 0x8000) {
            frame = cpu_read16(cpu, cpu->DB, 0xc58e + ((anim & 0x18) >> 2));
            if (anim & 0x4000) frame |= 0x8000;
        }
    }
    put(obj + (rear ? 0x36 : 0x30), frame ^ word(r + (rear ? 0x1e94 : 0x1e92)));
    unsigned prev = word(obj + (rear ? 0xbc : 0xba));
    if (prev & 0x8000) r[0x1b] |= 0x40;
    cpu->P &= ~CPU_P_C;
    cpu->A = cpu->Y = add(cpu, prev & 0x7fff, word(r + 2), 0);
    cpu->X = cpu_read16(cpu, cpu->DB, cpu->Y);
}

RACE_CODE RecompReturn SmkShape(CpuState *cpu, RecompCompiledEntry entry)
{
    uint8 *r = cpu->ram;
    uint16 pc = entry.entry_pc24;
    uint32 site;
    for (unsigned depth = 0;; ++depth) {
        if (pc == 0xc2e5 || pc == 0xccd2) {
            cpu->Y = cpu->X;
            if (pc == 0xccd2) {
                cpu->_flag_V = (r[0xc9 + word(r + 0xb8)] >> 6) & 1;
                if (cpu->_flag_V) cpu->Y += 2;
            }
            cpu->X = cpu_read16(cpu, cpu->DB, cpu->Y + 2);
            site = pc == 0xccd2 ? 0x80ccde : 0x80c2e9;
        } else {
            bool simple = pc == 0xc309;
            unsigned x = cpu->X;
            put(r + 2, simple ? x : cpu_read16(cpu, cpu->DB, x + 2));
            unsigned table = cpu_read16(cpu, cpu->DB, x + (simple ? 2 : 4));
            put(r + 4, table);
            unsigned rank = 0;
            while (word(r + 0x18) < cpu_read16(cpu, cpu->DB, table + rank)) rank += 2;
            if (simple) {
                cpu->A = cpu->Y = add(cpu, rank + 2, x, 1);
                cpu->X = cpu_read16(cpu, cpu->DB, cpu->Y + 1);
                site = 0x80c322;
            } else {
                orient(cpu, rank, pc);
                site = 0x80c359;
            }
        }
        list_position(cpu, cpu->X);
        pc = cpu_read16_bank_wrap(cpu, cpu->PB, cpu->X);
        if (depth < 3 && shape_pc(pc) && shape_supported(cpu, pc)) continue;
        if (pc == 0xbc1c || pc == 0xbc7e || pc == 0xbc86 || pc == 0xbc8b ||
            pc == 0xbd56 || pc == 0xbd5e || pc == 0xbd66 || pc == 0xbd6e || pc == 0xbd76) {
            entry.entry_pc24 = 0x800000 | pc;
            if (SmkIconReady(cpu, entry)) return SmkIcon(cpu, entry);
        }
        return transfer(cpu, pc, site);
    }
}

/* The flat, unobstructed route through $C91C and $CD1C. Elevation
 * uses an extra DSP command. Flashing and hidden karts have their own
 * return paths. The guard excludes all three before changing state. */
bool SmkVisibleReady(CpuState *cpu, RecompCompiledEntry entry)
{
    if (!ready(cpu, entry, true) || !shape_table(cpu->X)) return false;
    const uint8 *r = cpu->ram;
    unsigned obj = word(r + 0xb4);
    if (!object_ok(obj)) return false;
    if (entry.entry_pc24 == 0x80c91c) return !byte_pair(r + obj + 0x1f);
    return !word(r + obj + 0x8e) && !word(r + obj + 0x82) && word(r + obj + 0xa0) <= 0x100;
}

RecompReturn SmkVisible(CpuState *cpu, RecompCompiledEntry entry)
{
    uint8 *obj = cpu->ram + word(cpu->ram + 0xb4);
    if (entry.entry_pc24 == 0x80c91c) {
        cpu->A = 0;
        cpu->Y = cpu->X;
        uint16 pc = advance(cpu);
        if (pc != 0xcd1c || word(obj + 0x8e) || word(obj + 0x82) || word(obj + 0xa0) > 0x100)
            return transfer(cpu, pc, 0x80c944);
    }
    cpu->Y = cpu->X;
    cpu->X = word(obj + 0xa0);
    uint16 flags = cpu_read16(cpu, cpu->DB, 0xcd7c + cpu->X);
    cpu->A = flags & 0x5c;
    nz(cpu, cpu->A);
    cache_nz(cpu, flags);
    if (cpu->A) return finish(cpu, 0x80cd47);
    cpu->X = cpu->Y;
    uint16 pc = advance(cpu);
    entry.entry_pc24 = 0x800000 | pc;
    if (shape_pc(pc) && shape_supported(cpu, pc)) return SmkShape(cpu, entry);
    return transfer(cpu, pc, 0x80cd44);
}

#if !defined(SMK_SCRIPT_CALLS)
/* $F216. The two views save independent depth bins and draw the
 * previous one. Both reach this path with a zero word at +$6C. */
static void item_shape(CpuState *cpu, uint8 *item, unsigned view, unsigned depth)
{
    put(cpu->ram + 2, 0xf27f);
    put(cpu->ram + 4, 0xf2d7);
    unsigned rank = 0;
    while (rank < 14 && depth < cpu_read16(cpu, cpu->DB, 0xf2d7 + rank)) rank += 2;
    put_pair(cpu->ram + cpu->S - 1, 0);
    put(item + 0x78 + view, rank);
    cpu->X = cpu_read16(cpu, cpu->DB, 0xf283 + word(item + 0x74 + view));
}

/* $BB22 -> $F245. Skip only the idle $F3B6 item update. Live spawns
 * and special terrain retain the full generated callback. */
static RACE_CODE bool front_item(CpuState *cpu, unsigned obj)
{
    if (obj != 0x1a00 && obj != 0x1a80) return false;
    uint8 *r = cpu->ram, *item = r + obj;
    unsigned cursor = word(r + 0x3c), high = word(r + 0xcc);
    bool airborne = byte_pair(item + 0x1f) != 0;
    if (word(r + 0xb8) || (r[0xc9] & 0x40) || word(item + 0x6c) ||
        (word(item + 0x74) & 1) || word(item + 0x74) > 20 ||
        (cursor & 15) || cursor < 0x200 || cursor > 0x5f0 ||
        high < 0x380 || high > 0x680 || (cpu->S >= 0x200 && cpu->S < 0x1f40) ||
        (!airborne && ((word(item + 0x5a) & 0xc000) == 0x8000 || !ordinary_surface(r, obj))))
        return false;

    push_callback(cpu, 0x80bb22);
    put_pair(r + cpu->S - 1, 0xf24b);
    cpu->_flag_V = 0;
    list_position(cpu, 0xf24d);
    project_submit(cpu, true);
    list_position(cpu, 0xf24f);
    if (airborne) put(item + 0x68, 0x40);
    else ground_body(cpu);
    if (word(item + 0x30) == 0x140) put(item + 0x78, 20);
    list_position(cpu, 0xf253);
    uint16 pc;
    if (clip_body(cpu, &pc) != RECOMP_RETURN_NORMAL) {
        /* The immutable list continues through $C2FC / $C2E5 / $F216. */
        put(r + 0x1a, word(item + 0x14));
        item_shape(cpu, item, 0, word(r + 0x18));
        pc = cpu_read16_bank_wrap(cpu, cpu->PB, cpu->X);
        SmkIcon(cpu, (RecompCompiledEntry){0x800000u | pc, 0, 0});
    }
    return true;
}

/* $BBB2 -> $CC45 ($CC89) -> $CC5D. The rear player has a fixed
 * position. The ordinary grounded $D37A route skips the item overlay
 * and returns through $CC7B -> $DA56 -> $C627 and a single icon. */
static RACE_CODE bool rear_player(CpuState *cpu, unsigned obj)
{
    uint8 *r = cpu->ram, *kart = r + obj;
    if (obj != 0x1000 || word(r + 0xca) != 0x8000 ||
        word(r + 0xb8) != 2 || word(r + 0xaa) != obj ||
        byte_pair(kart + 0x1f) || word(kart + 0xa0) || word(kart + 0x84) ||
        word(kart + 0xe4) >= 0x400 || (kart[0xe2] & 0x28) || (kart[0x6f] & 0x80))
        return false;
    unsigned mode = word(kart + 0xae);
    unsigned function = mode & 0x7e;
    if ((mode & 1) || (function >= 0x20 && (function < 0x40 || function > 0x52))) return false;
    unsigned facing = word(kart + 0xbc), frame = facing & 0x7fff;
    uint16 angle = word(kart + 0x2a) - word(r + 0x96);
    unsigned cursor = word(r + 0x3c), high = word(r + 0xcc);
    if (frame > 0x15e || (frame & 1) || angle < 0x800 || angle >= 0xf800 ||
        (cursor & 15) || cursor < 0x200 || cursor > 0x5f0 || high < 0x500 || high > 0x680)
        return false;

    push_callback(cpu, 0x80bbb2);
    put(r + 0x18, 0x108);
    put(kart + 0x0e, 0x108);
    put(kart + 0x34, 0xffd6);
    put(kart + 0x3a, 0xffd6);
    put(kart + 0x3c, 0xffd6);
    put(r + 0x1c, 0xff80);
    put(kart + 0x32, 0xff80);
    put(kart + 0x3e, 0xff80);
    /* $CD9C adds the same height delta to a different base. */
    put(r + 0x1e, 0xffd6);
    display_height(cpu, kart, 0xffd6);

    /* $CF8D uses the rear descriptor and rear scratch at $1E20. */
    put(r + 0x1e3e, facing);
    put(r + 0x1e3c, cpu_read8(cpu, cpu->DB, 0xcf2f + ((frame >> 1) & 15)));
    put(r + 0xfb8, word(r + 0xfa0));
    kart[0xe2] &= ~0x10;
    put(kart + 0x8e, 0);
    put(r + 0x1e64, 0);
    put(r + 0x1e62, 0);
    uint8 *stack = r + cpu->S;
    put_pair(stack - 9, 0xd383);
    put_pair(stack - 7, 0xd503);
    put_pair(stack - 5, 0x1e20);
    put_pair(stack - 3, 0xcff0);
    cpu->X = 0xcc65;
    sprite_attribute(cpu);

    /* Depth $108 gives rank zero. The angle guard excludes the
     * special $C682 steering animation. $DBD6/$DBDB both jump to
     * $BC86 after restoring X when the selected kart is grounded. */
    put(r + 2, 0xda62);
    put(r + 4, 0xdd35);
    orient(cpu, 0, 0xc5df);
    uint16 pc = cpu_read16_bank_wrap(cpu, cpu->PB, cpu->X);
    if (frame < 0x20) {
        put_pair(stack - 1, cpu->X);
        pc = 0xbc86;
    }
    SmkIcon(cpu, (RecompCompiledEntry){0x800000u | pc, 0, 0});
    return true;
}

/* $BBB2 -> $C70D -> $CC09 and $BBC2 -> $E509 -> $E4FB.
 * The rear camera draws the previous projection while the DSP produces
 * the next one. Reject unsupported lists and effects before touching
 * WRAM or starting a DSP command. */
static RACE_CODE bool rear_callback(CpuState *cpu, unsigned obj, enum RearList list)
{
    bool driver = list == REAR_KART, item = list == REAR_ITEM;
    uint8 *r = cpu->ram, *entity = r + obj;
    if (r[0xcb] != 0x80 || word(r + 0xb8) != 2) return false;
    unsigned owner = 0, type = 0;
    if (item) {
        /* $F263 -> $CCD2 -> $F311. Only the two fixed slots and the
         * literal or owner-indexed palette routines at $F346/$F34C. */
        if (obj != 0x1a00 && obj != 0x1a80) return false;
        type = word(entity + 0x70);
        if (type == 8 || type == 10) {
            owner = word(entity + 0x6a);
            if (owner < 0x1000 || owner > 0x1700 || (owner & 255) ||
                (word(r + owner + 0x12) & ~14u)) return false;
        } else if (type != 0 && type != 12) return false;
    } else if (driver) {
        if (obj > 0x1700 || (obj & 255) || word(entity + 0x8e) ||
            word(entity + 0x82) || word(entity + 0xa0) ||
            byte_pair(entity + 0x1f)) return false;
    } else if (obj < 0x1840 || obj > 0x19c0 || (obj & 0x7f) != 0x40) {
        return false;
    }

    unsigned d = word(entity + 0x0e), count = word(r + 0x1efa);
    bool project = (!driver || d < word(r + 0xfba)) && count < word(r + 0x1efc);
    unsigned selected = 0x1000 | ((r[0x38] & 7) << 8);
    if (!project && (!driver || selected == obj)) return false;

    unsigned v = word(entity + 0x34), h = word(entity + 0x32);
    bool visible = project && d < 0x300 && (uint16)(v + 0xa0) < 0xc0 &&
                   (uint16)(h + 0x110) < 0x120;
    if (visible) {
        /* In the verified ROM these even offsets in $DA62 select
         * ordinary $BC1C/$BC7E/$BD5E/$BD76 sprite descriptors. */
        if (item) {
            if (word(entity + 0x6c) || (word(entity + 0x76) & 1) ||
                word(entity + 0x76) > 20) return false;
        } else if (driver) {
            unsigned prev = word(entity + 0xbc) & 0x7fff;
            if (prev < 0x20 || prev > 0x15e || (prev & 1) || word(entity + 0x84)) return false;
        } else if (word(r + 0x124) != 0x13 && (word(entity + 0x14) & 0xc000)) {
            /* Some object tables have no flipped coordinate pointers.
             * Stage $13 replaces both flip flags before the lookup. */
            return false;
        }
        unsigned cursor = word(r + 0x3c), high = word(r + 0xcc);
        if ((cursor & 15) || cursor < 0x200 || cursor > 0x5f0 ||
            high < 0x500 || high > 0x680) return false;
    }

    push_callback(cpu, list == REAR_OBJECT ? 0x80bbc2 : 0x80bbb2);
    cpu->Y = cpu->X;
    cpu->_flag_V = 0;
    if (!project) {
        put(entity + 0x36, 0x140);
        cpu->A = selected;
        cpu->_flag_C = selected >= obj;
        list_position(cpu, 0xcc1d);
        finish(cpu, 0x80c6e3);
        return true;
    }
    if (item) {
        unsigned palette = 0x8000;
        if (owner) {
            unsigned index = word(r + owner + 0x12);
            put(entity + 0x14, word(entity + 0x14) | cpu_read16(cpu, cpu->DB, 0xf371 + index));
            palette = cpu_read16(cpu, cpu->DB, 0xf361 + index);
        }
        put(entity + 0x7c, palette);
        put(entity + 0x7e, palette);
        /* $F311's stack words are overwritten by $CA32 below. */
        if (word(entity + 0x36) == 0x140) put(entity + 0x7a, 20);
    }
    cpu->A = count;
    cpu->_flag_C = 0;
    unsigned start = driver ? 0xcc09 : item ? 0xf26b : 0xe4fb;
    list_position(cpu, start);
    project_submit(cpu, !driver);
    if (driver) {
        list_position(cpu, 0xcc0b);
        sprite_attribute(cpu);
    } else {
        if (!item && word(r + 0x124) == 0x13) put(entity + 0x14, 0x400);
        put(r + 0x1a, word(entity + 0x14));
    }

    /* PHX and the indexed JSR at $CA32 leave both words in memory,
     * even when $C9B2 immediately rejects the previous coordinates. */
    put_pair(r + cpu->S - 1, start + 6);
    put_pair(r + cpu->S - 3, 0xca39);
    if (visible) {
        put(r + 0x18, d);
        put(r + 0x1e, v);
        put(r + 0x1c, h);
        put(r + 0x1efa, count + 1);
        cpu->S -= 4;
        if (item) {
            item_shape(cpu, entity, 2, d);
        } else {
            put(r + 2, driver ? 0xda62 : 0xe582);
            put(r + 4, 0xdd35);
            unsigned rank = 0;
            while (rank < 20 && d < cpu_read16(cpu, cpu->DB, 0xdd35 + rank)) rank += 2;
            if (driver) orient(cpu, rank, 0xc5df);
            else cpu->X = cpu_read16(cpu, cpu->DB, 0xe586 + rank);
        }
        uint16 pc = cpu_read16_bank_wrap(cpu, cpu->PB, cpu->X);
        SmkIcon(cpu, (RecompCompiledEntry){0x800000u | pc, 0, 0});
        cpu->S += 2; /* PLX after the icon's RTS */
    }

    /* $C8B1. Preserve the old on-screen position for the next pass. */
    put(entity + 0x3c, word(entity + 0x3a));
    put(entity + 0x3e, h);
    cpu->P &= ~CPU_P_C;
    uint16 x = ~projection_x(cpu) - 0x7f;
    put(r + 0x1c, x);
    put(entity + 0x32, x);
    uint16 y = projection_y(cpu, 0xff00, 0x9a);
    put(r + 0x1e, y);
    put(entity + 0x3a, y);
    put(entity + 0x34, y);
    uint16 next = projection_read(cpu, cpu->DB, 0x6000);
    put(r + 0x18, next);
    put(entity + 0x0e, next);
    cpu->_flag_C = next >= 0x300;
    if (cpu->_flag_C) {
        cpu->X = obj;
        cpu->Y = start + 10;
        cpu->A = 0x140;
        put(entity + 0x36, cpu->A);
        nz(cpu, cpu->A);
        cache_nz(cpu, cpu->A);
        finish(cpu, 0x80c916);
    } else {
        /* The zero height check in $C947 skips the extra DSP multiply. */
        cpu->A = driver ? 0 : next;
        cpu->Y = start + (driver ? 12 : 10);
        list_position(cpu, cpu->Y + 2);
        finish(cpu, 0x80c6e3);
    }
    return true;
}
#endif
