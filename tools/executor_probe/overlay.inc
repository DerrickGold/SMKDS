// Both boots pin the same pages and use the same call sites. Only the target pointers differ.

#include "compact_v2.h"
enum { kTestRuns = BENCH_COUNT };
typedef void (*BenchFn)(CpuState *, const uint8 *);
static BenchFn targets[kTestRuns];
static SnesDsCodeLease hold[3];
unsigned bench_calls, bench_load_ticks[3], bench_page_bytes[3], bench_valid, bench_active;
static unsigned held;
extern uint32_t SnesDs_Clock(void);

void BenchInvoke(CpuState *cpu, const uint8 *code, unsigned id)
{
    ++bench_calls;
    targets[id](cpu, code);
}

void BenchDrop(void)
{
    for (unsigned i = 0; i < kTestRuns; i++)
        targets[i] = sr_compact_run;
    while (held)
        SnesDs_CodeRelease(&hold[--held]);
}

void BenchPin(bool use_native)
{
    unsigned n = 0;
    for (unsigned j = 0; j < 3; ++j) {
        unsigned t0 = SnesDs_Clock();
        if (!SnesDs_CodeAcquire(&cache, kPages + j, 0, &hold[j]))
            goto fail;
        bench_load_ticks[j] = SnesDs_Clock() - t0;
        ++held;
        const uint32_t *base = hold[j].entry;
        unsigned bytes = bench_page_bytes[j] = hold[j].overlay->loaded_size;
        if (bytes < 12 || base[0] != kPageMagic || base[2] != (uintptr_t)base ||
            base[1] > (bytes - 12) / 4 || base[1] > kTestRuns - n)
            goto fail;
        for (unsigned i = 0; i < base[1]; ++i) {
            unsigned off = base[3 + i];
            if (!(off & 1) || (off & ~1u) < (3 + base[1]) * 4 || off >= bytes)
                goto fail;
            targets[n++] = use_native ? (BenchFn)((uintptr_t)base + off) : sr_compact_run;
        }
    }
    if (n == kTestRuns) {
        bench_valid = 1;
        bench_active = use_native;
        return;
    }
fail:
    BenchDrop();
}
