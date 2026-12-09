/* Test-only adapter. The generated graph has no HLE declarations. Install
 * the independent native oracle on a private dispatch row for pass three. */
typedef RecompReturn (*Oracle)(CpuState *, RecompCompiledEntry);
static const struct Fixture *fixture;
#define REGION(name, pc, header) {pc, header, Test##name##Ready, Smk##name}
#define DECLARE(name) extern RecompReturn Smk##name(CpuState *, RecompCompiledEntry)
DECLARE(Karts);
DECLARE(Scan);
DECLARE(Timers);
DECLARE(Pairs);
DECLARE(Nearby);
static const struct Fixture {
    uint32 entry, header;
    Guard ready;
    Oracle body;
} fixtures[] = {
    REGION(Karts, 0x80877b, 0x80877e),
    REGION(Scan, 0x808e60, 0x808e6d),
    REGION(Scan, 0x808e91, 0x808e9e),
    REGION(Timers, 0x80f8f8, 0x80f906),
    REGION(Pairs, 0x819751, 0x81976a),
    REGION(Nearby, 0x8196e3, 0x819714),
};
#undef REGION
#undef DECLARE

#ifdef SMK_CHECK_GRAPH_STATE
enum { region_passes = 4 };
static unsigned other_starts, other_exits, other_retries;
#else
enum { region_passes = 3 };
#endif
static unsigned pass, activations[region_passes];

/* Count executed entry envelopes separately from inferred IR savings. The
 * fallback already has other call optimizations, so these totals can differ
 * from the number of call edges traversed by the new helper. */
uint32 TestEnterUnnamed(CpuState *cpu, uint16 offset)
{
    activations[pass]++;
    return sr_function_enter_unnamed(cpu, offset);
}

static struct Counts {
    unsigned calls, nested, writes, removed, cross;
} pending, totals;
static unsigned starts, repeats, exits, retries, commits, fields;
static int find_fixture(void)
{
    for (unsigned i = 0; i < sizeof fixtures / sizeof fixtures[0]; i++) {
        if (fixtures[i].entry == address) {
            fixture = &fixtures[i];
            memset(activations, 0, sizeof activations);
#ifdef SMK_CHECK_GRAPH_STATE
            other_starts = other_exits = other_retries = 0;
#endif
            totals = pending = (struct Counts){0};
            starts = repeats = exits = retries = commits = fields = 0;
            return 1;
        }
    }
    return 0;
}

/* Count only traversed blocks in completed iterations. Discard all credit
 * for speculative work on a failed iteration, including nested returns. */
static void accept_iteration(void)
{
    totals.calls += pending.calls;
    totals.nested += pending.nested;
    totals.writes += pending.writes;
    totals.removed += pending.removed;
    totals.cross += pending.cross;
    pending = (struct Counts){0};
}

int sr_test_region(uint32 header, int event, uint32 pc, unsigned depth,
                   unsigned writes, unsigned removed, unsigned cross)
{
    // A rollback can now complete by resuming at a caller checkpoint.
    // Classify it once. Discard pending work on the failed partial path.
    static bool rolled_back;
    if (event == 0) rolled_back = false;
    if (event == 3) rolled_back = true;
#ifdef SMK_CHECK_GRAPH_STATE
    // Keep the original isolated counters comparable. The fourth pass
    // checks the same CPU and memory with all reachable guards active.
    if (pass == 3) {
        if (header != fixture->header) {
            if (event == 0) other_starts++;
            if (event == 3) other_retries++;
            if (event == 4 && pc) {
                if (rolled_back) other_retries--;
                other_exits++;
            }
        }
        return 1;
    }
#endif
    if (pass != 1 || header != fixture->header) return 0;
    switch (event) {
    case 0: starts++; break;
    case 1:
        pending.calls += depth != 0;
        pending.nested += depth > 1;
        pending.writes += writes;
        pending.removed += removed;
        pending.cross += cross;
        break;
    case 2: repeats++; accept_iteration(); break;
    case 3: retries++; pending = (struct Counts){0}; break;
    case 4:
        if (pc) {
            if (rolled_back) retries--;
            exits++;
            accept_iteration();
        }
        commits++;
        fields += writes;
        break;
    default: fail("unexpected region event");
    }
    return 1;
}

static RecompReturn oracle(CpuState *cpu)
{
    uint32 context = sr_function_enter(cpu, "oracle", address, 0);
    RecompCompiledEntry source = {address, 0, 0};
    if (!fixture->ready(cpu, source)) fail("HLE oracle declined fixture");
    RecompReturn result = fixture->body(cpu, source);
    RecompStackPop();
    return cpu_finish_hle_return(cpu, result, (uint16)context, (uint8)(context >> 16));
}

static void check_counts(void)
{
    printf("region %06x starts=%u backedges=%u exits=%u retries=%u calls=%u nested=%u writes=%u removed=%u cross=%u commits=%u fields=%u baseline=%u optimized=%u",
        address, starts, repeats, exits, retries, totals.calls, totals.nested,
        totals.writes, totals.removed, totals.cross, commits, fields, activations[0], activations[1]);
#ifdef SMK_CHECK_GRAPH_STATE
    printf(" other_starts=%u other_exits=%u other_retries=%u", other_starts, other_exits, other_retries);
#endif
    putchar('\n');
    if (!starts || !repeats || !exits || starts != exits + retries ||
        !totals.calls || !totals.cross || !activations[0] || activations[1] > activations[0] ||
        totals.writes <= fields || (address == 0x80877b && !totals.nested))
        fail("whole-loop fast path was not exercised");
    if (address == 0x80877b &&
        (retries || exits != 512 || repeats != 7 * exits || activations[1] >= activations[0]))
        fail("incomplete kart loop or nested call elimination");
}
