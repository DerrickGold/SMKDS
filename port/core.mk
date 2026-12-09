# Build the shared runtime and the generated game for ARM9.
.PHONY: all
all: build/core/libsmk.a

CC := arm-none-eabi-gcc
CXX := arm-none-eabi-g++
AR := arm-none-eabi-gcc-ar

RT := $(SNESDS_RUNTIME)
RUNTIME_CONFIG := $(SNESDS_ROOT)/include/snesds_runtime_config.h
CORE_MAKEFILE := $(firstword $(MAKEFILE_LIST))
# Independent knobs: memory layout must not silently switch off unrelated work.
SMK_HIROM_FAST ?= 1
SMK_DSP_WORD_ACCESS ?= 1
SMK_HDMA_WORD_WRITES ?= 1
SMK_DSP_HOT_ARM ?= 0
SMK_BANK_FAST_BUS ?= $(if $(filter 1,$(SMK_FAST_BANKS)),2,1)
CORE_CONFIG := $(wildcard build/core/config.json)
SOURCES := $(shell cat $(SNESDS_ROOT)/runtime-sources.txt $(SNESDS_ROOT)/runtime-dsp1-sources.txt)
RUNTIME_OBJECTS := $(addprefix build/core/rt/,$(patsubst %.cpp,%.o,$(SOURCES:.c=.o)))
GENERATED := $(filter-out gen/snesds_code_page_%.c,$(sort $(wildcard gen/*.c)))
GENERATED_OBJECTS := $(addprefix build/core/,$(GENERATED:.c=.o))
INCLUDES := -Igen -I$(SNESDS_ROOT)/include -I$(RT)/include -I$(RT)/src \
    -I$(RT)/src/core -I$(RT)/src/runner -I$(RT)/src/snes -I$(RT)/src/support \
    -I$(RT)/src/snes/accuracy/include
# The ROM is paged from the card unless SNESDS_ROM_PAGING=0 keeps it whole in RAM.
ROM_DEFS := $(if $(filter 0,$(SNESDS_ROM_PAGING)),,-DSNESRECOMP_ROM_PAGING=1)
CFLAGS := -mthumb -mcpu=arm946e-s+nofp -specs=$(BLOCKSDS)/sys/crts/ds_arm9.specs \
    -Os -std=gnu11 -ffunction-sections -fdata-sections -fno-strict-aliasing \
    $(SNESDS_RUNTIME_DEFS) $(ROM_DEFS) $(INCLUDES) -MMD -MP \
    -DSNESRECOMP_FAST_BUS_DSP1_WORDS=$(SMK_DSP_WORD_ACCESS) \
    -DSNESRECOMP_HDMA_WORD_WRITES=$(SMK_HDMA_WORD_WRITES)
CXXFLAGS := $(filter-out -std=gnu11,$(CFLAGS)) -std=gnu++20 -fno-exceptions -fno-rtti

# SMK_HOT_ARM=1: the bus, the call and return helpers, the PPU and the DSP-1 program as
# ARM -O2 code. Every instruction the game runs goes through them; the rest stays Thumb -Os.
HOT := src/core/cpu_state.c src/core/common_cpu_infra.c src/core/return_boundary.c \
    src/core/paired_tail.c src/core/call_boundary.c src/core/recomp_hw.c src/core/common_rtl.c \
    src/snes/ppu.c src/snes/dma.c src/snes/cart.c src/snes/snes.c src/snes/snes_other.c \
    src/runner/runner_ppu_services.c
# SMK_FAST_BUS: the runtime's bus specialisation (runtime_config.h). 1 routes bank-zero
# accesses to their own entry points everywhere, which also shrinks the call sites. 2 adds
# inline low-RAM and ROM reads, but only in the shared compact operations and the runtime,
# where a few thousand sites serve the whole game. The fast profile uses it in all generated code.
ifneq ($(filter 1 2,$(SMK_FAST_BUS)),)
CFLAGS += -DSNESRECOMP_FAST_BUS=1
else
CFLAGS += -DSNESRECOMP_FAST_BUS=0
endif
# SMK_SHIPPING=1: the generated tree came from the compact shipping profile, and the
# runtime drops the diagnostics that profile no longer feeds.
ifeq ($(SMK_SHIPPING),1)
CFLAGS += -DSNESRECOMP_COMPACT_SHIPPING=1 -DSNESRECOMP_COMPACT_OPERATIONS_O2=1
endif
# SMK_BLOCK_TRACE=latest: remember only the block running now, one store, in place of the
# 64-entry history ring every block writes. The ring is for reading out of a RAM dump after
# a fault; nothing on the DS reads it.
ifeq ($(SMK_BLOCK_TRACE),latest)
CFLAGS += -DSNESRECOMP_BLOCK_TRACE_MODE=2
endif
CXXFLAGS := $(filter-out -std=gnu11,$(CFLAGS)) -std=gnu++20 -fno-exceptions -fno-rtti

# The experimental stock build links the Thumb core with size LTO.
ifeq ($(SMK_STOCK_SIZE),1)
# Only the experimental shared N/Z emitter consumes this attribute.
build/core/gen/compact_v2.o: CFLAGS += '-DSNESRECOMP_COMPACT_NZ_ATTRIBUTES(name)=__attribute__((noipa,section(".itcm.compact_nz"),target("arm"),optimize("O2")))'
CFLAGS += -Oz -flto=8
CXXFLAGS += -Oz -flto=8
endif

ifeq ($(SMK_HOT_ARM),1)
$(addprefix build/core/rt/,$(HOT:.c=.o)) build/core/gen/dsp1_program.o: \
    CFLAGS := $(patsubst -Os,-O2,$(patsubst -mthumb,-marm,$(filter-out -Oz,$(CFLAGS))))
endif
# SMK_HOT_ARM=2: everything as ARM -O2, to see what the code generator's output can do
# when size is no object.
ifeq ($(SMK_HOT_ARM),2)
CFLAGS := $(patsubst -Os,-O2,$(patsubst -mthumb,-marm,$(CFLAGS)))
CXXFLAGS := $(filter-out -std=gnu11,$(CFLAGS)) -std=gnu++20 -fno-exceptions -fno-rtti
endif

# After the per-file settings above, so it adds to them.
ifeq ($(SMK_FAST_BUS),2)
$(RUNTIME_OBJECTS) build/core/gen/compact_v2.o: CFLAGS += -USNESRECOMP_FAST_BUS -DSNESRECOMP_FAST_BUS=2 \
    $(if $(filter 1,$(SMK_HIROM_FAST)),-DSNESRECOMP_FAST_BUS_HIROM_SIZE=0x80000)
$(RUNTIME_OBJECTS): CXXFLAGS += -USNESRECOMP_FAST_BUS -DSNESRECOMP_FAST_BUS=2
endif

# Change only sr_compact_run. Shared operations, banks and page flags stay intact.
ifeq ($(SMK_THUMB_SIZE_EXECUTOR),1)
build/core/gen/compact_v2.o: CFLAGS += -USNESDS_ARM_COMPACT_RUN -DSNESDS_ARM_COMPACT_RUN=0 \
    '-DSNESRECOMP_COMPACT_RUN_ATTRIBUTES=__attribute__((target("thumb"),optimize("Os")))'
endif

ifeq ($(SMK_BANK_FAST_BUS),2)
scene-flags build/core/race.o $(filter-out build/core/gen/compact_v2.o,$(GENERATED_OBJECTS)): CFLAGS += \
    -USNESRECOMP_FAST_BUS -DSNESRECOMP_FAST_BUS=2 \
    $(if $(filter 1,$(SMK_HIROM_FAST)),-DSNESRECOMP_FAST_BUS_HIROM_SIZE=0x80000)
endif

# The DSP wrapper is C++, separate from the generated command program.
ifeq ($(SMK_DSP_HOT_ARM),1)
build/core/rt/src/snes/dsp1_unit.o: CXXFLAGS := $(patsubst -Os,-O2,$(patsubst -mthumb,-marm,$(filter-out -Oz,$(CXXFLAGS))))
endif

ifeq ($(SMK_DIRECT_PROJECTION),1)
build/core/rt/src/snes/dsp1_unit.o: CXXFLAGS += -DSNESRECOMP_DSP1_DIRECT_PROJECTION=1
endif

# Overlays use the same bank macros and header search paths as the resident
# objects. They are linked separately and cannot use LTO or ITCM placement.
.PHONY: scene-flags
scene-flags:
	@printf '%s\n' $(filter-out -flto% -Oz -MMD -MP -specs=% -DSNESDS_LTO_ITCM=%,$(CFLAGS)) -w

# Keep the race replacements in the compact core. Only generated references
# pull them into the link. The adapter itself stays independent of the DSP path.
ifeq ($(SMK_DIRECT_PROJECTION),1)
build/core/race.o: CFLAGS += -DSNESRECOMP_DSP1_DIRECT_PROJECTION=1
endif
ifneq ($(wildcard gen/script_calls.h),)
# Keep one build policy for configured and discovered handlers. Only
# the generated adapter may differ between the two kinds of scripts.
# Swap the scalar DSP read placement for whole-response and script admission.
build/core/rt/src/core/cpu_state.o: CFLAGS += -DSNESRECOMP_HOT_SCRIPT_CALLS=1
build/core/rt/src/snes/dsp1_unit.o: CXXFLAGS += -DSNESRECOMP_HOT_SCRIPT_CALLS=1
endif

# A compiler-only run must leave the weak raster interrupt unresolved.
# Without the manual list walker compact_v2.c owns the generated adapter.
ifneq ($(SMK_GAME_HLE),0)
GAME_HLE_OBJECTS := build/core/race.o
ifneq ($(wildcard gen/script_calls.h),)
# The existing C list walker includes the adapter with its own Thumb attributes.
build/core/gen/compact_v2.o: CFLAGS += -DSNESRECOMP_SCRIPT_OWNER_EXTERNAL=1
build/core/race.o: CFLAGS += -DSMK_SCRIPT_CALLS=1
build/core/race.o: gen/script_calls.h
endif
build/core/race.o: port/hle/race.c $(RUNTIME_CONFIG) $(CORE_MAKEFILE) $(CORE_CONFIG)
	@mkdir -p $(@D)
	@$(CC) $(CFLAGS) -c $< -o $@

endif

build/core/libsmk.a: $(RUNTIME_OBJECTS) $(GENERATED_OBJECTS) $(GAME_HLE_OBJECTS)
	@rm -f $@
	@$(AR) rcs $@ $^

build/core/rt/%.o: $(RT)/%.c $(RUNTIME_CONFIG) $(CORE_MAKEFILE) $(CORE_CONFIG)
	@mkdir -p $(@D)
	@$(CC) $(CFLAGS) -c $< -o $@

build/core/rt/%.o: $(RT)/%.cpp $(RUNTIME_CONFIG) $(CORE_MAKEFILE) $(CORE_CONFIG)
	@mkdir -p $(@D)
	@$(CXX) $(CXXFLAGS) -c $< -o $@

build/core/gen/%.o: gen/%.c $(RUNTIME_CONFIG) $(CORE_MAKEFILE) $(CORE_CONFIG)
	@mkdir -p $(@D)
	@$(CC) $(CFLAGS) -w -c $< -o $@

# Headers and included sources each object was built from, so a runtime change rebuilds it.
-include build/core/race.d $(RUNTIME_OBJECTS:.o=.d) $(GENERATED_OBJECTS:.o=.d)
