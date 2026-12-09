#include "snesrecomp/game/apu_sync.h"
#include "snesrecomp/game/cpu.h"
#include "snesrecomp/game/generated_support.h"
#include "snesrecomp/game/runtime.h"
#include "snes/snes.h"

extern Snes *g_snes;

bool SmkSoundDelayWide(CpuState *cpu, RecompCompiledEntry source)
{
    // Reset and the sound-bank loader enter with IRQ and NMI disabled.
    return !source.compiled_x && !cpu->emulation && !cpu->x_flag &&
           cpu->_flag_I && !g_snes->nmiEnabled;
}

RecompReturn SmkSoundDelay(CpuState *cpu, RecompCompiledEntry source)
{
    (void)source;
    /* $81:F4FD is LDX #$4000, then DEX/BNE and RTL. A taken
     * iteration costs five CPU cycles and the final BNE costs one fewer.
     * The bypassed instructions include the three-cycle LDX and six-cycle RTL.
     * Apply the runtime's 2:7 APU clock ratio to this explicit delay.
     * A single bus catch-up would clamp the wait to 10,000 SPC cycles. */
    enum { cpu_cycles = 0x4000 * 5 - 1 + 3 + 6,
           apu_cycles = cpu_cycles * 2 / 7 };
    RtlApuLock();
    rtl_accumulate_apu_catchup();
    snes_catchupApu(g_snes);
    apu_runCycles(g_snes->apu, apu_cycles);
    RtlApuUnlock();
    g_main_cpu_cycles_estimate += cpu_cycles;

    cpu->X = 0;
    cpu->_flag_N = 0;
    cpu->_flag_Z = 1;
    cpu->S += 3;
    cpu->PB = cpu_read8(cpu, 0, cpu->S);
#ifdef __NDS__
    /* The final upload delay is called at $81:F468. Rebase frame-paced SPC
     * ticks here so the sound driver has time to accept the next command. */
    if (cpu->PB == 0x81u && cpu_read16_dp(cpu, (uint16_t)(cpu->S - 2u)) == 0xf46bu)
        RtlFinishSynchronousApuTransfer();
#endif
    return RECOMP_RETURN_NORMAL;
}
