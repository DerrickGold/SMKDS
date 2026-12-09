// Only after saving the report and releasing the overlays. No live game state is needed again.

static void ABKernel(FILE *f, const char *bank, volatile uint16_t *p, bool executable)
{
    // A position-independent stream of adds to r0 followed by bx lr.
    for (unsigned thumb = 0; thumb < 2; thumb++) {
        for (unsigned bytes = 256; bytes <= 16384; bytes *= 8) {
            unsigned half = bytes / 2;
            for (unsigned i = 0; i < half; i++) {
                unsigned end = thumb ? 1 : 2;
                unsigned value =
                    thumb ? (i + 1 == half ? 0x4770 : 0x3001)
                          : (i + end >= half ? ((i & 1) ? 0xe12f : 0xff1e) : ((i & 1) ? 0xe280 : 0x0001));
                p[i] = value;
            }
            DC_FlushRange((void *)p, bytes);
            IC_InvalidateRange((void *)p, bytes);
            bool good = true;
            for (unsigned i = 0; i < half; i++) {
                unsigned word =
                    thumb ? (i + 1 == half ? 0x4770 : 0x3001)
                          : (i + 2 >= half ? ((i & 1) ? 0xe12f : 0xff1e) : ((i & 1) ? 0xe280 : 0x0001));
                if (p[i] != word)
                    good = false;
            }
            unsigned (*kernel)(unsigned) = (void *)((uintptr_t)p | thumb);
            for (unsigned k = 0; k < 3; k++) {
                unsigned ops = thumb ? half - 1 : half / 2 - 1;
                unsigned reps = 65536 / (ops + 1), sum = 0;
                unsigned start = SnesDs_Clock();
                if (good && executable)
                    for (unsigned j = 0; j < reps; j++)
                        sum = kernel(sum);
                unsigned cycles = SnesDs_Clock() - start;
                unsigned checksum = 0;
                start = SnesDs_Clock();
                for (unsigned i = 0; i < 8192; i++)
                    checksum += p[(i * 16u) & (half - 1)];
                unsigned reads = SnesDs_Clock() - start;
                fprintf(f, "bank,%s,%s,%u,%u,%u,%u,%u,%u,%u,%u,%08x\n", bank, thumb ? "thumb" : "arm",
                        bytes, k, good, executable, cycles, ops * reps, sum, reads, checksum);
            }
        }
    }
}
static void ProbeBanks(FILE *f)
{
    unsigned ip = CP15_GetInstructionPermissions(), dp = CP15_GetDataPermissions();
    uint8_t g = VRAM_G_CR, i = VRAM_I_CR;
    fprintf(f, "mpu,%08x,%08x,%08x,%08x,%02x,%02x\n", ip, dp, (unsigned)CP15_GetInstructionCachable(),
            (unsigned)CP15_GetDataCachable(), g, i);
    fprintf(f, "bank,location,isa,bytes,trial,verified,executable,exec_ticks,expected,actual,read_ticks,"
               "checksum\n");
    // Only try the stock BlocksDS region map. Never alter MPU permissions.
    bool stock = CP15_GetRegion(0) == 0x04000033u;
    for (unsigned n = 1; n < 8; n++) {
        u32 reg = CP15_GetRegion(n);
        if (!(reg & 1u))
            continue;
        unsigned bits = ((reg >> 1) & 31u) + 1;
        if (bits >= 32 || ((reg ^ 0x06894000u) >> bits) == 0 || ((reg ^ 0x068a0000u) >> bits) == 0)
            stock = false;
    }
    // The three code slots have been released. Gameplay never resumes.
    ABKernel(f, "main", (volatile uint16_t *)SNESDS_STOCK_HEAP_END, true);
    if (stock && (dp & 15) == 3) {
        if (!(g & VRAM_ENABLE)) {
            vramSetBankG(VRAM_G_LCD);
            ABKernel(f, "G", VRAM_G, (ip & 15) == 3);
            VRAM_G_CR = g;
        }
        if (!(i & VRAM_ENABLE)) {
            vramSetBankI(VRAM_I_LCD);
            ABKernel(f, "I", VRAM_I, (ip & 15) == 3);
            VRAM_I_CR = i;
        }
    }
    fprintf(f, "end_banks\n");
}
