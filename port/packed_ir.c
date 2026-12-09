#if SNESDS_STOCK_PACKED_IR && !SNESDS_STOCK_RESIDENT_IR

#include "snesds_shared.h"
#include "compact_v2.h"
#include "snesds_records.h"

enum {
    kFilePages = SNESDS_PACKED_IR_BYTES / SNESDS_RECORD_PAGE_BYTES,
    kColdSlots = (SNESDS_STOCK_IR_CACHE_SIZE - SNESDS_PACKED_IR_HOT_BYTES) / SNESDS_RECORD_PAGE_BYTES,
};

_Static_assert(SNESDS_PACKED_IR_HOT_BYTES % SNESDS_RECORD_PAGE_BYTES == 0, "unaligned packed IR prefix");
_Static_assert(SNESDS_PACKED_IR_BYTES % SNESDS_RECORD_PAGE_BYTES == 0, "unaligned packed IR asset");
_Static_assert(SNESDS_PACKED_IR_HOT_BYTES + SNESDS_RECORD_PAGE_BYTES <= SNESDS_STOCK_IR_CACHE_SIZE, "no room for packed IR cache");

static SnesDsRecordSlot s_slots[kColdSlots];
static uint8 s_page_slot[kFilePages + 1];
__attribute__((used, externally_visible)) unsigned g_packed_ir_loads;

static SnesDsRecords s_records = {
    .path = SNESDS_PACKED_IR_FILE,
    .data = (uint8 *)SNESDS_STOCK_IR_CACHE_ADDR,
    .file_bytes = SNESDS_PACKED_IR_BYTES,
    .hot_bytes = SNESDS_PACKED_IR_HOT_BYTES,
    .slot_count = kColdSlots,
    .slots = s_slots,
    .page_slot = s_page_slot,
    .loads = &g_packed_ir_loads,
};

#if SNESDS_STOCK_HYBRID_IR
bool SmkPreparePackedRecords(void)
{
    return SnesDs_PrepareRecords(&s_records);
}
#endif

void sr_compact_run_cached(CpuState *cpu, uint32 descriptor)
{
    SnesDs_RunRecord(&s_records, cpu, descriptor, sr_compact_run);
}

#endif
