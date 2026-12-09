// Two launches of the same recording. Save counters before attempting the VRAM test.

#include <snesrecomp/game/runtime.h>
#include <nds/arm9/cp15.h>
#include <stdlib.h>
extern void BenchDrop(void);
extern void BenchPin(bool);
extern unsigned bench_calls, bench_load_ticks[3], bench_page_bytes[3], bench_valid, bench_active;
extern volatile uint32_t g_smk_scene_info[40];
extern u32 g_snesds_vblanks;
extern u32 SnesDs_Clock(void);
static volatile unsigned bench_defer;
static char pathAB[64];
static unsigned native_test;
bool bench_fill;
typedef struct {
    unsigned game, scan, prep, finish, idle, stalls, under, sync, wait, rom, romtime, loads, defers, vbl,
        elapsed, calls, n, filled;
} StatsAB;
static StatsAB ab[2], beforeAB;
unsigned bench_filled;
void ABInit(void)
{
    BenchDrop();
    snprintf(pathAB, sizeof pathAB, "%s:/smk-ab1.csv", isDSiMode() ? "sd" : "fat");
    if (fatInit(2, false)) {
        FILE *f = fopen(pathAB, "r");
        if (f) {
            char line[192];
            while (fgets(line, sizeof line, f)) {
                if (!strcmp(line, "done,packed\n"))
                    native_test = 1;
                if (!strcmp(line, "done,thumb\n"))
                    native_test = 0;
            }
            fclose(f);
        }
    }
    printf("Test %s, auto save\n", native_test ? "Thumb" : "packed");
}
void ABFrame(unsigned n)
{
    if (n == 1700)
        bench_fill = native_test;
    if (n == 2800)
        bench_fill = false;
    if (n == 3000)
        BenchPin(native_test);
    if (n == 1800 || n == 3200) {
        beforeAB = (StatsAB){.vbl = g_snesds_vblanks,
                             .elapsed = SnesDs_Clock(),
                             .calls = bench_calls,
                             .defers = bench_defer,
                             .filled = bench_filled};
    }
    if ((n > 1800 && n <= 2800) || (n > 3200 && n <= 4200)) {
        const TraceFrame *r = &g_snesds_trace_frames[(n - 1) % kFrames];
        StatsAB *a = &ab[n > 3200];
        a->game += r->game;
        a->scan += r->scanout - r->idle;
        a->prep += r->prepare;
        a->finish += r->finish;
        a->idle += r->idle;
        a->stalls += r->audio_stalls;
        a->under += r->audio_underruns;
        a->sync += r->sync_count;
        a->wait += r->sync_ticks;
        a->rom += r->rom_loads;
        a->romtime += r->rom_ticks;
        a->loads += r->overlay_loads;
        a->n++;
        if (n == 2800 || n == 4200) {
            a->elapsed = SnesDs_Clock() - beforeAB.elapsed;
            a->vbl = g_snesds_vblanks - beforeAB.vbl;
            a->calls = bench_calls - beforeAB.calls;
            a->defers = bench_defer - beforeAB.defers;
            a->filled = bench_filled - beforeAB.filled;
        }
    }
}
static void ProbeBanks(FILE *f);
void ABFinish(void)
{
    BenchDrop();
    bench_fill = false;
    unsigned hash = 2166136261u;
    for (unsigned i = 0; i < 131072; i++)
        hash = (hash ^ g_ram[i]) * 16777619u;
    const char *kind = native_test ? "thumb" : "packed";
    bool valid = bench_valid && native_test == bench_active && ab[1].calls && ab[1].n == 1000 &&
                 ab[0].n == 1000 && !ab[1].loads && !g_smk_scene_info[5];
    FILE *f = fopen(pathAB, "a");
    consoleClear();
    if (f) {
        fprintf(f, "run,%s,%u,%u,%08x,%u,%u,%u\n", kind, bench_valid, bench_active, hash,
                (unsigned)g_smk_scene_info[5], (unsigned)g_smk_scene_info[6],
                (unsigned)g_smk_scene_info[7]);
        fprintf(f, "page,number,bytes,ticks\n");
        for (unsigned j = 0; j < 3; j++)
            fprintf(f, "page,%u,%u,%u\n", j, bench_page_bytes[j], bench_load_ticks[j]);
        fprintf(f, "test,kind,n,vblank,elapsed,game,scan,prepare,finish,idle,queue_stall,starved,syncs,"
                   "sync_ticks,roms,rom_ticks,loads,defer,selected_calls,filled_lines\n");
        for (unsigned i = 0; i < 2; i++) {
            StatsAB *a = ab + i;
            fprintf(f, "test,%s,%u,%u,%u,%u,%u,%u,%u,%u,%u,%u,%u,%u,%u,%u,%u,%u,%u,%u\n",
                    i ? kind : (native_test ? "fill" : "no_fill"), a->n, a->vbl, a->elapsed, a->game,
                    a->scan, a->prep, a->finish, a->idle, a->stalls, a->under, a->sync, a->wait, a->rom,
                    a->romtime, a->loads, a->defers, a->calls, a->filled);
        }
        fprintf(f, "%s,%s\n", valid ? "done" : "invalid", kind);
        bool ok = !ferror(f);
        if (fclose(f) != 0)
            ok = false;
        printf("%s %s\n", kind, (ok && valid) ? "saved" : "invalid");
        f = fopen(pathAB, "a");
        if (f) {
            ProbeBanks(f);
            fclose(f);
        }
        printf("Finished. Power off.\n");
    } else
        printf("CSV write failed.\n");
    for (;;)
        swiWaitForVBlank();
}
