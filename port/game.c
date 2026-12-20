/* NDS host adapter for the Super Mario Kart static recompilation.
 * The frame ordering follows the desktop adapter in src/main.c. The cartridge's DSP-1 is a
 * NEC uPD77C25; its program is translated to C at build time from the player's firmware. */
#include <stdio.h>
#include <stdlib.h>
#include <nds/arm9/console.h>
#include <string.h>

#include "snesds.h"
#include "snesds_replay.h"
#include "player_menu.h"
#include "snesds_shared.h"
#if SNESDS_VIDEO_SPLIT_LCD
#include "snesds_split.h"
#include "race_lcd.h"
#if !SMK_CROP_LCD
#include <nds/arm9/input.h>
#include "race_options.h"
#include "race_sky.h"
#if SMK_FINISH_PREFETCH
#include "finish_prefetch.h"
static SmkFinishHints s_finish;
#endif
static SmkRaceOptions s_race_options;
#endif
#endif
#include "snesrecomp/game/bootstrap.h"
#include "snesrecomp/game/cpu.h"
#include "snesrecomp/game/generated_support.h"
#include "snesrecomp/game/runtime.h"
#include "snesrecomp/game_runtime.h"
#include "snesrecomp/runner.h"
#include "snesrecomp/dsp1_program.h"
#include "snesrecomp/apu_packets.h"
#include "snesrecomp/platform_hooks.h"
#include "funcs.h"
#if SNESDS_STOCK_RESIDENT_IR || SNESDS_STOCK_HYBRID_IR
#include "compact_v2.h"
#endif

#if SNESDS_STOCK_RAM
/* The US cartridge has 2 KiB of save RAM allocated by cart_load_paged. */
SNESDS_BOOT_HEAP(smk_sram, SNESDS_HEAP_CHUNK(2048u));
#endif

extern const SrDsp1Program g_sr_dsp1_program;

static const SnesRunnerApi *s_api;
static uint32_t s_resume_pc, s_nmi_vector, s_irq_vector;
static bool s_parked;
static bool s_inside_main;
static void *s_host_sp, *s_game_sp;
static SnesDsReplay s_replay;
extern bool g_fail;

#if SNESDS_VIDEO_SPLIT_LCD
bool SnesDs_SplitViews(SnesDsViews *views)
{
#if SMK_CROP_LCD
    return SmkRaceViews(g_ram, views);
#else
#if SMK_FINISH_PREFETCH
    SmkFinishPrefetch(&s_finish, g_ram);
#endif
    if (!SmkOptionsViews(&s_race_options, g_ram, views)) return false;
    SmkSetSky(g_ram, views);
    return true;
#endif
}
#endif

volatile uint32_t g_smk_frame;
volatile uint32_t g_smk_nmis;
volatile uint32_t g_smk_irqs;
volatile uint32_t g_smk_last_pc;
volatile uint32_t g_smk_dispatch_source;
volatile uint32_t g_smk_failure;

__attribute__((noreturn, cold))
static void ReportFailure(unsigned code, const char *reason, const SrRunnerEvent *event)
{
    g_smk_failure = code;
    g_smk_last_pc = event ? event->pc24 : s_resume_pc;
    if (event) g_smk_dispatch_source = event->source_pc24;

#if SNESDS_VIDEO_SPLIT_LCD
    SnesDs_VideoHalt();
#endif
    // The stats panel leaves only two scrollable lines. Give the report
    // the whole bottom screen so the platform's abort footer cannot erase it.
    consoleSetWindow(NULL, 0, 0, 32, 24);
    consoleClear();
    printf("SMKDS halted  code %u\n%s\nFrame %lu\n", code, reason, (unsigned long)g_smk_frame);
    if (event) {
        printf("Runtime %u  %s\n", (unsigned)event->error_code, event->label ? event->label : "");
        printf("Source %06lx  Target %06lx\n", (unsigned long)event->source_pc24,
               (unsigned long)event->pc24);
    }
    printf("Resume %06lx\n", (unsigned long)s_resume_pc);
    printf("A %04x  X %04x  Y %04x\nS %04x  DB %02x  M%u X%u\n",
           g_cpu.A, g_cpu.X, g_cpu.Y, g_cpu.S, g_cpu.DB, g_cpu.m_flag, g_cpu.x_flag);
    printf("Cup %u  Round %u  Track %02x\n",
           1u + g_ram[0x150], 1u + g_ram[0x152], g_ram[0x124]);
    fflush(stdout);
    abort();
}

__attribute__((noreturn))
static void Fail(unsigned code, const char *reason)
{
    ReportFailure(code, reason, NULL);
}

static void Observe(void *data, SrRunnerHandle *runner, const SrRunnerEvent *event)
{
    (void)data;
    (void)runner;
    if (event->type != SR_EVENT_ERROR) return;
    ReportFailure(10, "SNES runtime error", event);
}

static void Suspend(void *unused)
{
    (void)unused;
    SnesDs_CoroutineSwitch(&s_game_sp, s_host_sp);
}

/* A host tick can continue a suspended polling loop within the same CPU
 * activation. The runtime preserves the active return scopes over the yield. */
static void PollWait(CpuState *cpu, uint32_t pc, uint32_t address, uint32_t width)
{
    (void)address;
    (void)width;
    if (cpu != &g_cpu || cpu->emulation || !s_inside_main)
        Fail(1, "poll wait outside native mainline");
    s_resume_pc = pc;
    cpu_yield_execution(Suspend, NULL);
}

static void Checkpoint(CpuState *cpu, uint32_t pc)
{
    (void)cpu;
    s_resume_pc = pc;
    if (g_fail) Fail(2, "runtime stopped execution");
}

static void Mainline(void)
{
    CpuReturnScope scope;
    cpu_reset_scope_begin(&scope, &g_cpu);
    RecompReturn result = I_RESET_M1X1(&g_cpu);
    if (result == RECOMP_RETURN_TAILCALL)
        result = cpu_dispatch_pc_from(&g_cpu, g_tailcall_pc24,
                                      g_tailcall_miss_s, g_tailcall_src24);
    cpu_return_scope_end(&scope);
    if (result != RECOMP_RETURN_PARKED_WAIT)
        Fail(3, "reset returned before a parked wait");
    s_parked = true;
    Suspend(NULL);
    Fail(4, "resumed a retired mainline");
}

/* Use the saved guest stack and PC to enter the compiled hardware vector. */
static void Interrupt(uint32_t vector, SrInterruptKind kind)
{
    cpu_mirrors_to_p(&g_cpu);
    const CpuState saved = g_cpu;
    const uint32_t interrupted_pc = s_resume_pc;
    cpu_push_interrupt_frame(&g_cpu);
    cpu_write16(&g_cpu, 0, (uint16_t)(g_cpu.S + 2u), (uint16_t)interrupted_pc);
    g_cpu.PB = (uint8_t)(vector >> 16);
    g_cpu.host_return_valid = 0;
    g_cpu.P = (uint8_t)((g_cpu.P | CPU_P_I) & ~CPU_P_D);
    cpu_p_to_mirrors(&g_cpu);
    RtlGameEmitInterrupt(kind, SR_EVENT_INTERRUPT_ENTER, vector, 0,
                         SR_INTERRUPT_SCANLINE_UNKNOWN, "compiled-interrupt");
    const RecompReturn result = cpu_dispatch_pc_from(&g_cpu, vector, saved.S, interrupted_pc);
    RtlGameEmitInterrupt(kind, SR_EVENT_INTERRUPT_EXIT, vector, 0,
                         SR_INTERRUPT_SCANLINE_UNKNOWN, "compiled-interrupt");
    if (result == RECOMP_RETURN_PARKED_WAIT && !g_fail) {
        if (g_cpu_return_scope) Fail(5, "parked interrupt left a return scope");
        s_parked = true;
        return;
    }
    g_cpu.PB = saved.PB;
    g_cpu.host_return_valid = saved.host_return_valid;
    cpu_mirrors_to_p(&g_cpu);
    if (result != RECOMP_RETURN_NORMAL || g_fail)
        Fail(6, "interrupt did not complete");
}

/* Legacy profiles can link without the optional race replacements. */
extern bool SmkRasterInterrupt(CpuState *, uint32_t, uint32_t) __attribute__((weak));

static void Irq(void *context, uint32_t line)
{
    (void)context;
    (void)line;
    if (!g_cpu._flag_I) {
        if (!SmkRasterInterrupt || !SmkRasterInterrupt(&g_cpu, s_irq_vector, s_resume_pc))
            Interrupt(s_irq_vector, SR_INTERRUPT_IRQ);
        ++g_smk_irqs;
    }
}

#ifdef SMK_DTCM_STACK_PROBE
/* Replay-only DS layout. The top 2 KiB of the stack live in DTCM. The
 * remainder grows down into the last mirror of 4 MiB main RAM. DMA cannot
 * read DTCM and these guards cannot prove safety on untested paths. */
#define SMK_STACK_TOP 0x02ff4800u
#define SMK_STACK_BASE (SMK_STACK_TOP - SNESDS_STOCK_GAME_STACK_SIZE)
#define SMK_STACK_COOKIE 0xa598beefu
#define SMK_STACK_WORD(addr) (*(volatile uint32_t *)(addr))
_Static_assert(SNESDS_STOCK_IR_CACHE_ADDR + SNESDS_STOCK_IR_CACHE_SIZE <=
               SMK_STACK_BASE - 0xc00000u - 4u, "packed image overlaps stack");
_Static_assert(SNESDS_STOCK_ROM_CACHE2_ADDR + SNESDS_STOCK_ROM_CACHE2_SIZE <=
               0x023fc000u, "ROM cache overlaps SDK transfer area");
_Static_assert(SNESDS_STOCK_ROM_CACHE2_ADDR >= 0x023f4000u, "ROM cache overlaps stack");
#endif

#if SNESRECOMP_APU_IPL_BYTES && !defined(SMK_DISABLE_STARTUP_HLE) && !SNESDS_VIDEO_SW && !SNESDS_VIDEO_DUAL_SCREEN
#include "loading.h"
#endif

static void RunFrame(void)
{
#ifdef SMK_DTCM_STACK_PROBE
    if (SMK_STACK_WORD(SMK_STACK_BASE - 4) != SMK_STACK_COOKIE ||
        SMK_STACK_WORD(SMK_STACK_TOP) != SMK_STACK_COOKIE) __builtin_trap();
#endif
    if (!s_parked) {
        s_inside_main = true;
        SnesDs_CoroutineSwitch(&s_host_sp, s_game_sp);
        s_inside_main = false;
    }
    if (s_parked) s_resume_pc = g_cpu_wait_resume_pc24;
    if (RtlGameFrameBegin() < 0) Fail(7, "frame begin");
    const int transition = RtlGameFrameComplete(RTL_GAME_FRAME_DISPATCH_NMI_IF_ENABLED);
    if (transition < 0) Fail(8, "frame completion");
    if (transition & RTL_GAME_FRAME_NMI_ENTERED) {
        Interrupt(s_nmi_vector, SR_INTERRUPT_NMI);
        ++g_smk_nmis;
    }
#ifdef SMK_LOADING_BAR
    if (!g_smk_frame) SmkLoadingEnd();
#endif
    ++g_smk_frame;
    g_smk_last_pc = s_resume_pc;
}

static void DrawFrame(void)
{
    SrRunnerHandle *runner = RtlGameRunner();
    SrGenerationSnapshot generation = {.struct_size = SR_GENERATION_SNAPSHOT_V2_SIZE};
    const SrPpuFramePolicy policy = {.struct_size = SR_PPU_FRAME_POLICY_V2_SIZE};
    if (s_api->query_generations(runner, &generation) != SR_RESULT_OK ||
        RtlGameApplyPpuFramePolicy(&policy) != SR_RESULT_OK)
        Fail(9, "PPU frame policy");
    const SrPpuScanoutRequest request = {
        .struct_size = SR_PPU_SCANOUT_REQUEST_V2_SIZE,
        .lifetime_generation = generation.lifetime_generation,
        .irq_callback = Irq,
    };
    SrPpuScanoutResult result = {.struct_size = SR_PPU_SCANOUT_RESULT_V2_SIZE};
    if (s_api->run_ppu_scanout(runner, &request, &result) != SR_RESULT_OK)
        Fail(11, "PPU scanout");
}

#if SNESDS_STOCK_RESIDENT_IR
static bool LoadCompactRecords(void)
{
    _Static_assert(SNESDS_PACKED_IR_BYTES <= SNESDS_STOCK_IR_CACHE_SIZE,
                   "resident compact records exceed their RAM reservation");
    FILE *file = fopen(SNESDS_PACKED_IR_FILE, "rb");
    if (!file) return false;
    size_t bytes = fread((void *)SNESDS_STOCK_IR_CACHE_ADDR, 1, SNESDS_PACKED_IR_BYTES, file);
    const bool exact_size = bytes == SNESDS_PACKED_IR_BYTES && fgetc(file) == EOF && !ferror(file);
    fclose(file);
    return exact_size;
}
#endif

static bool Boot(void)
{
#if SNESDS_STOCK_HYBRID_IR
    extern bool SmkPreparePackedRecords(void);
    if (!SmkPreparePackedRecords()) {
        fprintf(stderr, "Could not load %s\n", SNESDS_PACKED_IR_FILE);
        return false;
    }
#endif
#if SNESDS_STOCK_RESIDENT_IR
    if (!LoadCompactRecords()) {
        fprintf(stderr, "Could not load %s\n", SNESDS_PACKED_IR_FILE);
        return false;
    }
#endif
    s_api = sr_runner_get_api(SR_RUNNER_ABI_VERSION);
    if (!s_api) return false;
#ifdef SMK_GENERATED_DSP_MATH
    // Initialize the formula-derived DSP tables once, before the first command.
    extern void SmkInitDspMath(void);
    SmkInitDspMath();
#endif
    if (!RtlAttachDsp1Program(&g_sr_dsp1_program, NULL, 0)) return false;
    /* The native-mode vectors, read through the helper that works paged or resident. */
    uint8_t nmi[2], irq[2];
    if (!RtlReadRom(RtlRomOffset(0xffea), nmi, sizeof nmi) ||
        !RtlReadRom(RtlRomOffset(0xffee), irq, sizeof irq)) return false;
    s_nmi_vector = nmi[0] | (uint32_t)nmi[1] << 8;
    s_irq_vector = irq[0] | (uint32_t)irq[1] << 8;
    RtlReset(1);
    cpu_state_init(&g_cpu, g_ram);
    const SrEventSubscription events = {
        .struct_size = SR_EVENT_SUBSCRIPTION_V2_SIZE,
        .event_mask = SR_EVENT_MASK_ERROR,
        .callback = Observe,
    };
    uint64_t token;
    if (s_api->subscribe_events(RtlGameRunner(), &events, &token) != SR_RESULT_OK)
        return false;
#if SNESDS_STOCK_RAM
#ifdef SMK_DTCM_STACK_PROBE
    extern char __sp_usr[], __dtcm_start[];
    if ((uintptr_t)__dtcm_start != 0x02ff4000u ||
        (uintptr_t)__sp_usr < SMK_STACK_TOP + 7168u) return false;
    SMK_STACK_WORD(SMK_STACK_BASE - 4) = SMK_STACK_COOKIE;
    SMK_STACK_WORD(SMK_STACK_TOP) = SMK_STACK_COOKIE;
    s_game_sp = SnesDs_CoroutinePrepare((void *)SMK_STACK_BASE,
                                      SNESDS_STOCK_GAME_STACK_SIZE, Mainline);
#else
    s_game_sp = SnesDs_CoroutinePrepare((void *)SNESDS_STOCK_GAME_STACK_ADDR,
                                      SNESDS_STOCK_GAME_STACK_SIZE, Mainline);
#endif
#else
    const size_t size = 112u * 1024u;
    void *stack = malloc(size);
    if (!stack) return false;
    s_game_sp = SnesDs_CoroutinePrepare(stack, size, Mainline);
#endif
    SnesDs_ReplayOpen(&s_replay, "nitro:/replay.rec", SNESDS_REPLAY_DENSE);
#ifdef SMK_LOADING_BAR
    if (s_game_sp) SmkLoadingStart();
#endif
    return s_game_sp != NULL;
}

static uint32_t Pad(uint32_t live, uint32_t frame)
{
#if SNESDS_HW_TRACE
    // The trace hotkey is read separately from the physical buttons.
    const uint32_t trace_keys = (1u << 10) | (1u << 11) | (1u << 2);
    if ((live & trace_keys) == trace_keys) live &= ~trace_keys;
#endif
#if SNESDS_VIDEO_SPLIT_LCD && !SMK_CROP_LCD
    // The host already scans the SDK packet once per guest frame.
    if ((keysHeld() | keysUp()) & KEY_TOUCH) {
        touchPosition pen = {0};
        const bool first = (keysDown() & KEY_TOUCH) != 0;
        if (first) touchRead(&pen);
        SmkRacePen(&s_race_options, SmkRaceActive(g_ram), (keysHeld() & KEY_TOUCH) != 0,
                   first, pen.px, pen.py);
    }
#endif
    // Preserve original inputs and WRAM for embedded reference recordings.
    uint32_t pad = SnesDs_ReplayPad(&s_replay, frame, live);
    if (SmkPlayerPanel(g_ram) && !SnesDs_ReplayActive(&s_replay))
        pad = SmkSinglePlayer(g_ram, pad);
    return pad;
}

static const RtlGameIdentity kIdentity = {
    .struct_size = RTL_GAME_IDENTITY_V1_SIZE,
    .game_id = "smk",
    .display_name = "Super Mario Kart",
    .save_name_prefix = "smk",
};

static const RtlGameExecutionApi kExecution = {
    .struct_size = RTL_GAME_EXECUTION_API_V4_SIZE,
    .run_frame = RunFrame,
    .draw_ppu_frame = DrawFrame,
    .execution_checkpoint = Checkpoint,
    .poll_wait = PollWait,
};

static const RtlGameModule kModule = {
    .abi_version = RTL_GAME_MODULE_ABI_VERSION,
    .struct_size = RTL_GAME_MODULE_V2_SIZE,
    .capabilities = RTL_GAME_MODULE_CAP_IDENTITY | RTL_GAME_MODULE_CAP_EXECUTION,
    .identity = &kIdentity,
    .execution = &kExecution,
};

#if SNESRECOMP_APU_IPL_BYTES && !defined(SMK_DISABLE_STARTUP_HLE)
static bool StartupUpload(CpuState *cpu, uint32_t pc, uint16_t address, uint8_t width)
{
    /* $81:F526 waits for the previous token. The next byte is in the
     * hidden B register, and $10-$12 plus Y addresses the following byte.
     * Only the reset uploader ($82:8000, continued in bank $83) is gated. */
    if (cpu != &g_cpu || !s_inside_main || g_smk_frame != 0 ||
        pc != 0x81f526u || address != 0x2140u || width != 1u ||
        cpu->emulation || !cpu->m_flag || cpu->x_flag || !cpu->_flag_I ||
        cpu->D > 0x1fedu || cpu->Y >= 0x7fffu || cpu->X < 3u ||
        cpu->S >= 0x1ffdu || cpu->PB != 0x81u ||
        cpu_read16_dp(cpu, (uint16_t)(cpu->S + 1u)) != 0xf4e2u ||
        cpu->ram[cpu->S + 3u] != 0x81u)
        return false;

    const uint16_t source = cpu_read16_dp(cpu, (uint16_t)(cpu->D + 0x10u));
    const uint8_t bank = cpu->ram[cpu->D + 0x12u];
    if (source != 0x8000u || (bank != 0x82u && bank != 0x83u)) return false;

    unsigned count = cpu->X - 1u;  // leave the final byte and next command to the game
    if (count > 0x7fffu - cpu->Y) count = 0x7fffu - cpu->Y;
    if (count > SR_APU_PACKET_WORDS) count = SR_APU_PACKET_WORDS;
    if (count < 2u) return false;

    uint16_t bytes[SR_APU_PACKET_WORDS + 1u];
    bytes[0] = cpu->A >> 8;
    for (unsigned i = 0; i < count; ++i)
        bytes[i + 1u] = cpu_read8(cpu, bank, (uint16_t)(source + cpu->Y + i));

    SrApuPacketReply reply;
    if (!RtlApuTransferIplBytes((uint8_t)cpu->A, bytes, count, &reply)) return false;
    if (reply.count) {
        const uint8_t token = (uint8_t)(cpu->A + reply.count);
        cpu->Y = (uint16_t)(cpu->Y + reply.count);
        cpu->X = (uint16_t)(cpu->X - reply.count);
#ifdef SMK_LOADING_BAR
        SmkLoadingProgress((bank - 0x82u) * 0x8000u + cpu->Y);
#endif
        cpu->A = (uint16_t)(bytes[reply.count] << 8 | token);
        /* The skipped JSR has already left the same return word on the
         * guest stack on entry to this loop. REP/SEP captured the successful
         * compare's carry. LDA [$10],Y writes P's N/Z before CPY and XBA
         * update the flag mirrors. */
        cpu->P = (uint8_t)((cpu->P & ~(CPU_P_C | CPU_P_N | CPU_P_Z)) |
            CPU_P_C | (bytes[reply.count] & CPU_P_N) |
            (bytes[reply.count] == 0u ? CPU_P_Z : 0u));
        cpu->_flag_C = 0u;  // CPY #$8000, with no crossing in a batch
        cpu->_flag_N = token >> 7;
        cpu->_flag_Z = token == 0u;
    }
    if (reply.tail_polls) {
        const uint8_t token = (uint8_t)cpu->A;
        cpu->_flag_C = token >= reply.last_reply;
        cpu->_flag_N = (uint8_t)(token - reply.last_reply) >> 7;
        cpu->_flag_Z = token == reply.last_reply;
    }
    return true;
}
#endif

static const SnesDsGame kGame = {
    .title = "SMK DS",
    .module = &kModule,
    .boot = Boot,
    .crop_top = 16,
    /* A race is a split screen of two 112-line halves. Each half keeps its lines 4-99:
     * the HUD starts on line 3 and nothing but floor lies below line 99. */
    .split_top = 4,
    .split_lower = 116,
    .pad = Pad,
    .spc_live_ports = true,
#if SNESRECOMP_APU_IPL_BYTES && !defined(SMK_DISABLE_STARTUP_HLE)
    .spc_packet_wait = StartupUpload,
#endif
    .external_rom = "fat:/smk.sfc",
    .external_rom_sha256 = "2ada8919688087be60a6a48cace8f877add60c45d2e5d09e2442faa55be62a49",
};

int main(int argc, char **argv)
{
    static char launch_path[kSnesDsLaunchPathCapacity];
    SnesDsGame game = kGame;
    if (argc > 0 && SnesDs_ResolveLaunchPath(argv[0], launch_path, sizeof launch_path))
        game.launch_path = launch_path;
    return SnesDs_Run(&game);
}
