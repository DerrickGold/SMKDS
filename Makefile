# All recipes, including clean, are relative to this game's checkout.
ifneq ($(realpath $(lastword $(MAKEFILE_LIST))),$(realpath Makefile))
$(error Run make from the SMKDS project root)
endif
linked_dir := $(shell for d in build build/.nds-tmp build/debug build/release build/go-cache; do if test -L "$$d"; then echo "$$d"; break; fi; done)
ifneq ($(linked_dir),)
$(error Refusing to write through the build directory symlink $(linked_dir))
endif

override TMPDIR := $(realpath .)/build/.nds-tmp
override GOTMPDIR := $(TMPDIR)
override GOCACHE := $(realpath .)/build/go-cache
export TMPDIR GOTMPDIR GOCACHE
export PYTHONDONTWRITEBYTECODE := 1

# Retain the same optimized stock profile for local testing and distribution.
JOBS ?= 8
GUEST_OPT ?= O2
DROP_UNREACHED ?= $(if $(GUEST_OPT),1,0)
FIT ?= $(if $(GUEST_OPT),1,0)
TILE0_REPEAT ?= 1
RACE_LCD ?= dual
SCRIPT_CALLS ?= 0
GAME_HLE ?= 1
STARTUP_UPLOAD ?= $(if $(filter 0,$(GAME_HLE)),scalar,manual)
MELONDS ?= $(or $(wildcard ../melonDS-bigram/build-core/melonds-stock),melonds-stock)
# The driver starts its own parallel make with JOBS, outside the parent jobserver.
.NOTPARALLEL:
.PHONY: all debug local release clean rebuild run help

all: release
local: debug
rebuild: clean release

.PHONY: prepare-build
debug release: | prepare-build
prepare-build:
	@mkdir -p "$(TMPDIR)"

debug release:
	@case "$(GUEST_OPT)" in ""|O2|O3) ;; *) echo 'GUEST_OPT must be O2, O3 or empty' >&2; exit 2;; esac
	@case "$(RACE_LCD)" in single|vram|dual|crop) ;; *) echo 'RACE_LCD must be single, vram, dual or crop' >&2; exit 2;; esac
	@case "$(TILE0_REPEAT)" in 0|1) ;; *) echo 'TILE0_REPEAT must be 0 or 1' >&2; exit 2;; esac
	@case "$(DROP_UNREACHED):$(FIT)" in [01]:[01]) ;; *) echo 'DROP_UNREACHED and FIT must be 0 or 1' >&2; exit 2;; esac
	@case "$@:$(SCRIPT_CALLS)" in debug:0|debug:1|debug:auto|release:0) ;; *) echo 'SCRIPT_CALLS must be 0 for release or 0, 1 or auto for debug' >&2; exit 2;; esac
	@case "$@:$(GAME_HLE):$(SCRIPT_CALLS)" in debug:0:0|debug:0:auto|debug:1:*|release:1:0) ;; *) echo 'GAME_HLE=0 requires debug with SCRIPT_CALLS=0 or auto' >&2; exit 2;; esac
	@case "$@:$(GAME_HLE):$(STARTUP_UPLOAD)" in debug:1:manual|debug:*:scalar|debug:*:auto|release:1:manual) ;; *) echo 'STARTUP_UPLOAD must be manual, scalar or auto. Manual requires GAME_HLE=1 and release requires manual.' >&2; exit 2;; esac
	@if [ "$@" = release ]; then GOWORK=off go test ./tools/release; fi
	@mkdir -p build/$@
	@echo "Building SMKDS ($@, 4 MiB). Log: build/$@/build.log"
	@MAKEFLAGS= MFLAGS= SMK_GAME_HLE="$(GAME_HLE)" SMK_STARTUP_UPLOAD="$(STARTUP_UPLOAD)" SMK_SCRIPT_CALLS="$(SCRIPT_CALLS)" SMK_JOBS="$(JOBS)" tools/smk nds-test --output build/$@ --race-lcd "$(RACE_LCD)" \
		$(if $(filter release,$@),--external-rom) $(if $(GUEST_OPT),-"$(GUEST_OPT)",--legacy-guest) \
		$(if $(filter 1,$(DROP_UNREACHED)),--drop-unreached,--no-drop-unreached) \
		$(if $(filter 1,$(TILE0_REPEAT)),--tile0-repeat,--no-tile0-repeat) \
		$(if $(filter 1,$(FIT)),--fit,--no-fit) \
		>build/$@/build.log 2>&1 || { tail -n 25 build/$@/build.log >&2; exit 1; }
	@echo "Built build/$@/SMKDS.nds"
	@if [ "$@" = release ]; then GOWORK=off go run ./tools/release smk.sfc dsp1.bin; fi

run: debug
	@runner="$(MELONDS)"; case "$$runner" in /*) ;; */*) runner="$$PWD/$$runner" ;; esac; \
		cd build/debug && exec "$$runner" SMKDS.nds --ram 0 --no-jit --arm9-cache timed

# The scene builder compiles in its own temporary directory every time.
clean:
	@rm -rf build/.nds-tmp build/go-cache
	@rm -f build/debug/SMKDS.nds build/debug/SMKDS.build.json build/debug/SMKDS.arm9.nm build/debug/SMKDS.arm7.nm build/debug/build.log \
		build/release/SMKDS-v0.3.0.zip build/release/SMKDS.nds.sha256 \
		build/release/SMKDS.nds build/release/SMKDS.build.json build/release/SMKDS.arm9.nm build/release/build.log

help:
	@echo 'make [release]  Cartridge, ZIP and checksums for external smk.sfc (build/release)'
	@echo 'make debug      Private cartridge with the ROM embedded (build/debug)'
	@echo 'make run        Build debug and launch the timed melonDS interpreter'
	@echo 'make clean      Clear Make outputs. Use make rebuild for a clean release.'
	@echo 'Options: JOBS=8 MELONDS=/path/to/melonds-stock GUEST_OPT=O2 (default), O3 or empty for legacy'
	@echo 'Options: DROP_UNREACHED=1 FIT=1 (both default to 0 with empty GUEST_OPT)'
	@echo 'RACE_LCD=dual (default), single (original layout), vram (bank test) or crop (96 rows). See BUILDING.md.'
	@echo 'TILE0_REPEAT=1 fills out-of-bounds Mode 7 pixels when requested. Compare with RACE_LCD=single TILE0_REPEAT=0.'
	@echo 'Debug only: GAME_HLE=0 uses decoded game routines and scalar uploads'
	@echo 'Debug only: STARTUP_UPLOAD=manual (with hooks), scalar or auto'
	@echo 'Debug only: SCRIPT_CALLS=1 for configured scripts or auto for discovery (default 0)'
