#!/usr/bin/env python3
"""Build the Super Mario Kart recompilation for Nintendo DS with the pinned snesrecomp-nds platform."""
import argparse
from hashlib import sha256
import json
import os
import re
import shutil
from pathlib import Path
import subprocess

from nds_paths import prepare_output
from nds_hotpaths import inline_hot_helpers, optimize_projection
from nds_race_layout import native_blocks, preload_records
from nds_build_manifest import (check_startup_upload, effective_policy, generation_evidence, itcm_report,
                                linked_memory, race_hle_banks, source_identity, startup_upload_kind)

ROOT = Path(__file__).resolve().parents[1]
ROM_DIGEST = "2ada8919688087be60a6a48cace8f877add60c45d2e5d09e2442faa55be62a49"
FIRMWARE_DIGEST = "91e87d11e1c30d172556bed2211cce2efa94ba595f58c5d264809ef4d363a97b"


def default_upstream():
    return Path(os.environ.get("SMK_UPSTREAM", ROOT))


def require_libraries(parser, root):
    for name in ("snesrecomp-go", "snesrecomp-nds"):
        if not (root / name / "go.mod").is_file():
            parser.error(f"Missing {name} in {root}. Run git submodule update --init --recursive "
                         "or point SMK_UPSTREAM at a directory with both libraries.")


# Keep the native budget based on the original discovery graph. Apply the
# region and packed-handler rewrites together only on final emission.
REGION_FLAGS = (
    "--experimental-packed-flow", "--experimental-packed-families",
    "--experimental-semantic-ir=fusion,summaries,calls,scalars,graphs,partial,live,"
    "boundaries,profit,nested,loops,chains,entries,proofs,shared-calls,callbacks",
)


def startup_upload_mode():
    manual = game_hle_enabled()
    mode = os.environ.get("SMK_STARTUP_UPLOAD", "manual" if manual else "scalar")
    if mode not in ("manual", "auto", "scalar") or (mode == "manual" and not manual):
        raise ValueError("Invalid startup upload selection for the game hook policy")
    return mode


def check_linked_upload(mode, linked_names):
    manual = any(name.partition(".")[0] == "StartupUpload" for name in linked_names)
    if manual != (mode == "manual"):
        raise ValueError("Linked startup upload callback does not match requested mode")
    return manual


def game_hle_enabled():
    value = os.environ.get("SMK_GAME_HLE", "1")
    if value not in ("0", "1"):
        raise ValueError("SMK_GAME_HLE must be 0 or 1")
    if value == "0" and os.environ.get("SMK_SCRIPT_CALLS") == "1":
        raise ValueError("GAME_HLE=0 requires SCRIPT_CALLS=0 or auto")
    return value == "1"


def script_evidence(output, mode):
    """Only a newly generated header can enable the script adapter."""
    header = output / "script_calls.h"
    if mode == "0":
        if header.exists():
            raise ValueError("Unexpected indexed script header in a build without script calls")
        return {}
    if header.is_symlink() or not header.is_file() or not header.read_bytes().strip():
        raise ValueError("The compiler omitted the requested indexed script header")
    evidence = {"script_calls": file_sha256(header), "manual_rear_hle": False}
    if mode == "auto":
        report = output / "script_calls.json"
        if report.is_symlink() or not report.is_file():
            raise ValueError("The compiler omitted the requested script discovery report")
        discovery = json.loads(report.read_text())
        if (not isinstance(discovery, dict) or discovery.get("mode") != "auto"
                or type(discovery.get("admitted_roots")) is not int or discovery["admitted_roots"] <= 0):
            raise ValueError("Expected automatic script discovery with at least one admitted root")
        evidence["script_discovery"] = file_sha256(report)
        evidence["script_config_present"] = os.path.lexists(ROOT / "recomp/nds-script-calls.cfg")
    else:
        evidence["script_contract"] = file_sha256(ROOT / "recomp/nds-script-calls.cfg")
    return evidence


def generate(upstream, output, jobs, shipping, tuning=False, dsp1_native_commands=False,
             packed_ir=False, native_short_runs=False, graph_race=False, hybrid_ir=False,
             packed_speed=False, tuned_ir=False, projection_ir=False, native_hotpaths=None, race_budget=None,
             compact_nz=False, compact_alu=None, packed_pairs=True, packed_layout=None, packed_fast_count=0,
             packed_secondary_calls=False, packed_secondary_split=0, direct_routes=False, native_select=False,
             decision_graphs=0, wram_regions=None, extra_phase_limit=0, phase_liveness=False, projection_math=False, dsp1_hle=False,
             compact_regions=False, guest_level=None, drop_unreached=False, fit=False):
    """The same generator command as tools/smk regen, into a tree of its own."""
    game_hle = game_hle_enabled()
    upload = startup_upload_mode()
    requested_scripts = os.environ.get("SMK_SCRIPT_CALLS", "0")
    if requested_scripts not in ("0", "1", "auto"):
        raise ValueError("SMK_SCRIPT_CALLS must be 0, 1 or auto")
    # The reference sizing pass shares the environment but never emits the adapter.
    scripts = requested_scripts if compact_regions else "0"
    if (drop_unreached or fit) and not guest_level:
        raise ValueError("Width pruning and fit require -O2 or -O3")
    if guest_level is not None and (not compact_regions or guest_level not in ('O2', 'O3')):
        raise ValueError('guest optimization requires stock regions and -O2 or -O3')
    if dsp1_hle and not dsp1_native_commands:
        raise ValueError("DSP-1 command HLE requires native commands")
    if projection_math and not dsp1_native_commands:
        raise ValueError("DSP projection math requires native commands")
    if phase_liveness and not dsp1_native_commands:
        raise ValueError("DSP phase liveness requires native commands")
    if extra_phase_limit and (not dsp1_native_commands or not 1 <= extra_phase_limit <= 512):
        raise ValueError("extra DSP phases need native commands and a limit of 1..512")
    if packed_secondary_split and not packed_secondary_calls:
        raise ValueError("split secondary tables require secondary calls")
    if packed_secondary_calls and not packed_fast_count:
        raise ValueError("secondary calls require a split packed executor")
    if not 0 <= packed_fast_count <= 253 or (packed_fast_count and not packed_speed):
        raise ValueError("packed handler placement requires packed speed and a count from 1 to 253")
    if packed_layout is not None and (not packed_speed or packed_layout not in ("handlers", "records", "both")):
        raise ValueError("packed layout requires packed speed and a known layout")
    if not packed_pairs and not (packed_speed and graph_race):
        raise ValueError("disabling packed pairs requires the packed-speed race graph")
    compiler = output.parent / "v2regen"
    build_env = dict(os.environ)
    build_env.setdefault("GOCACHE", str(ROOT / "build/go-cache"))
    subprocess.run(["go", "build", "-o", compiler, "./cmd/v2regen"],
                   cwd=upstream / "snesrecomp-go", env=build_env, check=True)
    observed = [flag for path in sorted((ROOT / "observed").glob("*.json"))
                for flag in ("--observed-dispatches", path)]
    output.mkdir(parents=True, exist_ok=True)
    cfg = ROOT / "recomp"
    if shipping:
        # The profile is chosen by a file in the configuration directory, so the bring-up
        # configuration stays as it is and a copy carries the file.
        cfg = output.parent / (output.name + "-cfg")
        shutil.rmtree(cfg, ignore_errors=True)
        cfg.mkdir(parents=True)
        for path in (ROOT / "recomp").glob("*.cfg"):
            if (not game_hle or requested_scripts == "auto") and path.name == "nds-script-calls.cfg":
                continue
            shutil.copy(path, cfg)
        if compact_regions:
            # Stock DS only. Use the same conditional entries for graph
            # discovery and emission. Keep the desktop cfg untouched.
            for bank, hooks in race_hle_banks(ROOT / "recomp/nds-race.hle"):
                with (cfg / f"bank{bank}.cfg").open("a") as stream:
                    stream.write("\n" + hooks.read_text())
        (cfg / "compact-code.json").write_text('"shipping"\n')
        if packed_ir:
            # The verified USA ROM is HiROM; keep its reset entry native.
            rom = (ROOT / "smk.sfc").read_bytes()
            vector = int.from_bytes(rom[0xfffc:0xfffe], "little")
            (cfg / "compact-hot-pcs.txt").write_text(f"{vector:06X}\n")
    native_hotpaths_enabled = tuning if native_hotpaths is None else native_hotpaths
    native_flags = ["--experimental-native-hotpaths"] if native_hotpaths_enabled else []
    if tuned_ir:
        native_flags.append("--experimental-tuned-ir")
    if projection_ir:
        native_flags.append("--experimental-dsp1-projection-ir")
    if native_short_runs:
        native_flags.append("--experimental-native-short-runs")
    command = [compiler, "regen", "--rom", ROOT / "smk.sfc", "--cfg-dir", cfg,
               "--out-dir", output, "--funcs-out", output / "funcs.h", "--jobs", str(jobs),
               "--compact-code", "--experimental-stored-targets",
               "--experimental-threaded-targets", "--experimental-parked-waits",
               "--experimental-internal-tails", "--allow-stubs", *native_flags, *observed]
    # Suppress callbacks before graph selection and final emission.
    # Keep the complete configuration, including all public restart PCs.
    if not game_hle:
        command.append("--no-hle-hooks")
    if compact_alu:
        command.append(f"--experimental-compact-alu={compact_alu}")
    if compact_nz:
        command.append("--experimental-compact-nz")
    if packed_speed:
        command.extend(("--experimental-packed-pairs", "--experimental-inline-packed-dispatch"))
    if graph_race:
        report_path = output.parent / f"{output.name}-regions.json"
        subprocess.run([*command, "--region-report", report_path, "--region-selector", "80:8062"], check=True)
        report = json.loads(report_path.read_text())
        selected, cost = native_blocks(report, output, race_budget if race_budget is not None else (11500 if hybrid_ir else 5750))
        profile = cfg / "compact-hot-pcs.txt"
        with profile.open("a") as stream:
            stream.writelines(f"{pc:06X}\n" for pc in sorted(selected))
        print(f"IR race graph selected {len(selected)} additional native block PCs.", flush=True)
    # Keep the discovery graph and its byte-based native selection fixed.
    # Only final emission varies. Threading and inlined dispatch stay enabled.
    if not packed_pairs:
        command.remove("--experimental-packed-pairs")
    if packed_fast_count:
        command.append(f"--experimental-packed-fast-count={packed_fast_count}")
    if direct_routes:
        command.append("--experimental-direct-routes")
    if native_select:
        command.append("--experimental-native-select")
    if decision_graphs:
        command.append(f"--experimental-decision-graphs={decision_graphs}")
    if wram_regions:
        command.append(f"--experimental-wram-regions={wram_regions}")
    if packed_secondary_calls:
        command.append("--experimental-packed-secondary-calls")
    if packed_secondary_split:
        command.append(f"--experimental-packed-secondary-split={packed_secondary_split}")
    if packed_layout:
        command.append(f"--experimental-packed-layout={packed_layout}")
    if compact_regions:
        if not (direct_routes and packed_speed and graph_race and shipping):
            raise ValueError("compact regions require the shipping packed race graph and direct routes")
        command.extend(REGION_FLAGS)
        if scripts != "0":
            contract = "auto" if scripts == "auto" else ROOT / "recomp/nds-script-calls.cfg"
            command.extend(("--experimental-script-calls", contract))
    if upload == "auto":
        command.append("-fipl-streams")
    if guest_level:
        # Keep graph discovery, the DSP compiler and host C flags unchanged.
        command.append('-' + guest_level)
    if drop_unreached:
        command.extend(('-fdrop-unreached', '--host-source', ROOT/'port/hle'))
    if fit:
        command.extend(('--program-report', output/'program-report.json'))
    # core.mk selects the adapter by header presence. Reused directories must
    # not let an earlier emission satisfy this request or enable it by accident.
    for name in ("script_calls.h", "script_calls.json"):
        (output / name).unlink(missing_ok=True)
    subprocess.run(command, check=True)
    script_policy = script_evidence(output, scripts)
    if graph_race:
        shutil.copyfile(report_path, output / "region-report.json")
        placement = {"native_block_pcs": len(selected), "original_record_alias_bytes": cost}
        if hybrid_ir:
            pinned = preload_records(report, output)
            (output / "race-preload.txt").write_text("".join(f"{name}\n" for name in pinned))
            placement["preload_records"] = len(pinned)
        (output / "race-layout.json").write_text(json.dumps(placement, indent=2) + "\n")
    # The DSP-1's program, translated from the player's firmware beside the game code.
    dsp_options = ["--native-commands"] if dsp1_native_commands else []
    if dsp1_hle:
        dsp_options.append("--experimental-dsp1-hle")
    if projection_math:
        dsp_options.append("--experimental-projection-math")
    if phase_liveness:
        dsp_options.append("--experimental-phase-liveness")
    if extra_phase_limit:
        dsp_options.extend(("--experimental-extra-phase-limit", str(extra_phase_limit)))
    subprocess.run([compiler, "dsp1", "--firmware", ROOT / "dsp1.bin",
                    "--out", output / "dsp1_program.c", *dsp_options], check=True)
    (output / "ir-optimizations.json").write_text(json.dumps({
        "tuned_ir": tuned_ir, "dsp1_projection_ir": projection_ir,
        "native_hotpaths": native_hotpaths_enabled, "compact_shipping": shipping,
        "legacy_helper_inlining": False, "packed_speed": packed_speed, "compact_nz": compact_nz,
        "compact_alu": compact_alu,
        "packed_pairs": packed_speed and packed_pairs,
        "packed_layout": packed_layout, "packed_fast_count": packed_fast_count,
        "direct_routes": direct_routes, "native_select": native_select,
        "decision_graphs": decision_graphs, "wram_regions": wram_regions,
        "packed_secondary_calls": packed_secondary_calls, "packed_secondary_split": packed_secondary_split,
        "game_hle": game_hle, "startup_upload_mode": upload,
        **({"manual_rear_hle": False} if not game_hle else {}),
        **script_policy,
        **({"locality": REGION_FLAGS} if compact_regions else {}),
        **({"guest_level": guest_level, "drop_unreached": drop_unreached, "fit": fit} if guest_level else {}),
        "graph_packed_pairs": graph_race and packed_speed,
        "native_short_runs": native_short_runs, "native_commands": dsp1_native_commands,
        **({"dsp1_hle": True} if dsp1_hle else {}),
        **({"projection_math": True} if projection_math else {}),
        **({"phase_liveness": True} if phase_liveness else {}),
        **({"extra_phase_limit": extra_phase_limit} if extra_phase_limit else {}),
        "compiler_source_identity": source_identity(upstream / "snesrecomp-go"),
    }, indent=2) + "\n")


def linked_projection(addresses):
    """GCC may specialize a live transaction entry during LTO."""
    return any(re.fullmatch(r"sr_dsp1_project06_begin(?:\.(?:isra|constprop|part)\.\d+)*", name)
               for name in addresses)


def uses_projection(generated):
    """Packed handlers and shared bodies can own the lowered DSP transaction."""
    # Stop at the first executable call. Generated externs also name this function.
    for path in generated.glob("*.c"):
        source = path.read_text()
        if "sr_dsp1_project06_begin" in source and any(
                "sr_dsp1_project06_begin(" in line and not line.lstrip().startswith("extern ")
                for line in source.splitlines()):
            return True
    return False


def file_sha256(path):
    return sha256(path.read_bytes()).hexdigest()


def write_core_config(work, generated, env):
    # Make sees source timestamps but cannot see compiler flags changing, or a
    # generated tree being replaced by another tree with older timestamps.
    source_digest = sha256()
    for path in sorted(generated.iterdir()):
        if path.is_file() and path.suffix in (".c", ".h", ".inc"):
            source_digest.update(path.name.encode() + b"\0" + bytes.fromhex(file_sha256(path)))
    config = {
        "generated_sha256": source_digest.hexdigest(),
        "roots": {key: str((work / key).resolve()) for key in ("gen", "runtime", "snesds")},
        "defines": {key: env.get(key, "") for key in (
            "BLOCKSDS", "SNESDS_RUNTIME_DEFS", "SNESDS_ROM_PAGING",
            "SMK_GAME_HLE", "SMK_HOT_ARM", "SMK_FAST_BUS", "SMK_SHIPPING", "SMK_BLOCK_TRACE",
            "SMK_FAST_BANKS", "SMK_DIRECT_PROJECTION", "SMK_STOCK_SIZE",
            "SMK_BANK_FAST_BUS", "SMK_DSP_HOT_ARM", "SMK_HIROM_FAST",
            "SMK_DSP_WORD_ACCESS", "SMK_HDMA_WORD_WRITES", "SMK_THUMB_SIZE_EXECUTOR",
        )},
    }
    stamp = work / "build/core/config.json"
    stamp.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(config, indent=2, sort_keys=True) + "\n"
    if not stamp.is_file() or stamp.read_text() != payload:
        stamp.write_text(payload)
    return config["generated_sha256"]


def video_flags(mode):
    if mode == "standard":
        return ""
    if mode == "indexed":
        # Keep absolute matrices for both fields. Enable independent Mode 7
        # map and character uploads as well as VRAM G for HBlank reads.
        return (" -DSNESDS_RASTER_ROW_INDEX=1 -DSNESDS_VIDEO_M7_VRAM_G=1"
                " -DSNESDS_VIDEO_SPARSE_UPDATES=1")
    if mode not in ("sparse", "affine"):
        raise ValueError("Unknown video policy")
    flags = " -DSNESDS_RASTER_ROW_INDEX=1 -DSNESDS_VIDEO_SPARSE_UPDATES=1"
    if mode == "affine":
        flags += (" -DSNESDS_VIDEO_M7_VRAM_G=1 -DSNESDS_VIDEO_M7_SPLIT_ADD=1"
                  " -DSNESDS_VIDEO_M7_AUTO_STEP=1 -DSNESDS_VIDEO_M7_STEP_DMA=1")
    return flags


def runtime_layout_flags(layout):
    if layout is None:
        return ""
    if layout not in ("compact", "transfers", "rom-index", "rom-rrip"):
        raise ValueError("unknown runtime layout")
    flags = " -DSNESRECOMP_FAST_WRAM_CALLS=1 -DSNESDS_SPLIT_ROM_HITS=1"
    if layout != "compact":
        flags += " -DSNESDS_ITCM_TRANSFERS=1"
    if layout in ("rom-index", "rom-rrip"):
        flags += " -DSNESDS_DTCM_ROM_INDEX=128 -DSNESRECOMP_COLD_BLOCK_HISTORY=1"
    if layout == "rom-rrip":
        flags += " -DSNESDS_ROM_RRIP=1"
    return flags


def prepare_core(upstream, generated, work, *, stock, apu_mode, resident_rom, hot_arm, fast_bus,
                 shipping, block_trace, itcm, tuning, projection, tile0_repeat, packed_asset,
                 resident_ir, dual_screen, hybrid_ir=False, bank_fast_bus=None, dsp_hot_arm=False,
                 hirom_fast=True, dsp_word_access=True, hdma_word_writes=True,
                 itcm_executor=False, hdma_plan=False, raster_spans=False, runtime_layout=None, video_mode="standard", generated_dsp_math=False, race_lcd="single"):
    if bank_fast_bus == 2 and fast_bus != 2:
        raise ValueError("bank fast bus 2 requires runtime fast bus 2")
    work.mkdir(parents=True, exist_ok=True)
    for name, source in (("gen", generated), ("port", ROOT / "port"),
                         ("snesds", upstream / "snesrecomp-nds"),
                         ("runtime", upstream / "snesrecomp-go/runtime")):
        path = work / name
        if path.is_symlink():
            if path.resolve() == source.resolve():
                continue
            path.unlink()
        path.symlink_to(source, target_is_directory=True)
    env = dict(os.environ, SNESDS_ROOT="snesds", SNESDS_RUNTIME="runtime",
               SNESDS_ROM_PAGING="0" if resident_rom else "1",
               SNESDS_ROM_SHADOW="0", SNESDS_STOCK_RAM="1" if stock else "0",
               SNESDS_SPC_BATCHING=apu_mode, SMK_HOT_ARM=str(hot_arm), SMK_FAST_BUS=str(fast_bus),
               SMK_SHIPPING="1" if shipping else "0", SMK_BLOCK_TRACE=block_trace,
               SMK_FAST_BANKS="1" if tuning and fast_bus == 2 else "0",
               SMK_DIRECT_PROJECTION="1" if projection else "0",
               SMK_STOCK_SIZE="1" if packed_asset else "0",
               SMK_BANK_FAST_BUS=str(bank_fast_bus if bank_fast_bus is not None else (2 if tuning and fast_bus==2 else 1)),
               SMK_DSP_HOT_ARM=str(int(dsp_hot_arm)), SMK_HIROM_FAST=str(int(hirom_fast)),
               SMK_DSP_WORD_ACCESS=str(int(dsp_word_access)), SMK_HDMA_WORD_WRITES=str(int(hdma_word_writes)))
    definitions = subprocess.check_output(["sh", "-ec", ". snesds/tools/env.sh; env -0"],
                                          cwd=work, env=env)
    env = dict(item.decode().split("=", 1) for item in definitions.split(b"\0") if item)
    # The hottest runtime functions run from ITCM: the DS layer's list, then this port's. --no-itcm links them
    # in main RAM with everything else, for comparison.
    if itcm and not packed_asset:
        snesds = upstream / "snesrecomp-nds"
        env.setdefault("SNESDS_ITCM_LIST",
                       f'{snesds / "itcm_runtime.txt"},{snesds / "itcm_compact.txt"},'
                       f'{ROOT / "port" / "itcm_hot.txt"}')
        env.pop("SNESDS_NO_ITCM", None)
    elif not itcm:
        env["SNESDS_NO_ITCM"] = "1"
    env.update(SNESDS_PORT_DIR="port", SNESDS_PORT_INC="-Igen", SNESDS_CORE_LIB="build/core/libsmk.a",
               SNESDS_PORT_DEFS="", SNESDS_BANNER_TITLE="SMK DS;Experimental local port")
    if block_trace == "latest":
        env["SNESDS_PORT_DEFS"] = "-DSNESRECOMP_BLOCK_TRACE_MODE=2"
    if generated_dsp_math:
        env["SNESDS_PORT_DEFS"] += " -DSMK_GENERATED_DSP_MATH=1"
    if startup_upload_mode() != "manual":
        env["SNESDS_PORT_DEFS"] += " -DSMK_DISABLE_STARTUP_HLE=1"
    # The race screen uses the DS layer's opt-in features for Mode 0 bands for the
    # horizon, the second OAM table the game loads for the lower view, and the brightened
    # colour window that draws the position number on the Mode 7 floor.
    env["SNESDS_CFLAGS"] = ("-DSNESDS_VIDEO_MODE0=1 -DSNESDS_OBJ_TABLES=2 -DSNESDS_VIDEO_M7_WINDOW=1 "
                          + ("-DSNESDS_VIDEO_DUAL_SCREEN=1 -DSNESDS_STATS=0 " if dual_screen else "")
                          + ("-DSNESDS_SCANOUT_ITCM=1 " if itcm and not dual_screen else "")
                          + ("-DSNESDS_VIDEO_M7_TILE0=1 " if tile0_repeat else "")
                          + ("-DSNESRECOMP_COMPACT_SHIPPING=1 " if shipping else "")
                          + env.get("SNESDS_CFLAGS", "")).strip()
    # Keep the dispatcher and SPC wait loop in ARM7 local memory. The
    # linker validates placement, including the 1 KiB minimum main stack.
    env["SNESDS_ARM7_LOCAL_IRQ"] = "1"
    env["SNESDS_ARM7_CFLAGS"] = (env.get("SNESDS_ARM7_CFLAGS", "") +
        " -DSNESDS_ARM7_INPUT_LINE=224 -DSNESDS_DSP_FILTER_PCM=1 -DSNESDS_ARM7_LOCAL_BRR=1")
    # Guarded ARM7 IPL handshakes retain packet timing and the scalar fallback.
    if stock and apu_mode == "upload" and "-DSNESDS_ARM7_IPL_HANDSHAKE" not in env["SNESDS_ARM7_CFLAGS"]:
        env["SNESDS_ARM7_CFLAGS"] += " -DSNESDS_ARM7_IPL_HANDSHAKE=2"
    env["SNESDS_CFLAGS"] += " -DSNESDS_ARM7_LOCAL_IRQ=1 -DSNESDS_DSP_MIX_GUARD=1"
    if video_mode != "standard" and (not raster_spans or dual_screen):
        raise ValueError("Sparse scanout needs single-screen raster spans")
    if tile0_repeat and video_mode not in ("standard", "indexed"):
        raise ValueError("Tile-zero fill requires indexed or standard video")
    env["SNESDS_CFLAGS"] += video_flags(video_mode)
    if race_lcd != "single":
        if dual_screen or not stock or video_mode != "indexed" or not tile0_repeat:
            raise ValueError("Race LCDs require stock indexed hardware video with tile-zero fill")
        env["SNESDS_CFLAGS"] += " -DSNESDS_ARM7_PCM_BANK_D=1"
        if race_lcd in ("dual", "crop"):
            env["SNESDS_CFLAGS"] += " -DSNESDS_VIDEO_SPLIT_LCD=1"
            if race_lcd == "crop":
                env["SNESDS_CFLAGS"] += " -DSMK_CROP_LCD=1 -DSNESDS_STATS=0"
    if itcm_executor:
        if not (packed_asset and itcm and resident_ir and bank_fast_bus == 2 and not resident_rom):
            raise ValueError("ITCM executor requires fast resident IR and bank fast bus 2")
        env["SNESDS_RUNTIME_DEFS"] += " -DSNESDS_ITCM_EXECUTOR=1"
        env["SNESDS_CFLAGS"] += " -DSNESDS_ITCM_EXECUTOR=1"
    if runtime_layout:
        if not (itcm_executor and fast_bus == 2 and shipping):
            raise ValueError("experimental runtime layout requires shipping, fast bus 2 and the ITCM executor")
        flags = runtime_layout_flags(runtime_layout)
        env["SNESDS_RUNTIME_DEFS"] += flags
        env["SNESDS_CFLAGS"] += flags
    if raster_spans:
        if not hdma_plan or dual_screen:
            raise ValueError("raster spans require a single screen and HDMA planning")
        env["SNESDS_RUNTIME_DEFS"] += " -DSNESRECOMP_HDMA_MATRIX_SPANS=1"
        env["SNESDS_CFLAGS"] += " -DSNESDS_SCANOUT_SPANS=1 -DSNESDS_SPARSE_AFFINE=1"
    if hdma_plan:
        if not (hdma_word_writes and packed_asset and itcm and resident_ir and bank_fast_bus == 2 and not resident_rom):
            raise ValueError("HDMA planning requires fast resident IR and HDMA word writes")
        env["SNESDS_RUNTIME_DEFS"] += " -DSNESRECOMP_HDMA_MATRIX_PLAN=1"
    if not stock:
        env.setdefault("SNESDS_LDFLAGS", "-Wl,--stub-group-size=524288")

    if packed_asset:
        # LTO uses the scene planner's placement header. A list or program
        # report exported by another build would trigger a second planner.
        env.pop("SNESDS_FIT_REPORT", None)
        env.pop("SNESDS_ITCM_LIST", None)
        if itcm:
            env["SNESDS_RUNTIME_DEFS"] += " -DSNESDS_LTO_ITCM=1"
        if itcm and resident_ir and not resident_rom and env["SMK_BANK_FAST_BUS"] == "2":
            env["SNESDS_RUNTIME_DEFS"] += " -DSNESDS_FAST_RESIDENT=1"
        if resident_ir or hybrid_ir:
            env["SNESDS_RUNTIME_DEFS"] += (
                " -DSNESDS_STOCK_RAM=1 -DSNESDS_ARM_COMPACT_RUN=1"
                " -DSNESRECOMP_PPU_HARDWARE_ONLY=1"
                " -DSNESRECOMP_COMPACT_THREADED_RUN=1"
            )
        if resident_ir:
            env["SNESDS_RUNTIME_DEFS"] += (
                " -DSNESDS_STOCK_RESIDENT_IR=1"
                f" -DSNESDS_STOCK_RESIDENT_IR_BYTES={packed_asset.stat().st_size}"
            )
        if hybrid_ir:
            env["SNESDS_RUNTIME_DEFS"] += (
                " -DSNESDS_STOCK_HYBRID_IR=1"
                " -DSNESDS_STOCK_HYBRID_IR_CACHE_BYTES=114688"
                " -DSNESDS_STOCK_HYBRID_IR_VIDEO_STAGE=1"
            )
            env["SNESDS_PACKED_RECORD_OPTS"] = "-marm -O2 -flto=8"
        env["SNESDS_PACKED_IR_ASSET"] = str(packed_asset)
        env["SNESDS_RUNTIME_DEFS"] += " -DSNESDS_STOCK_PACKED_IR=1 -DSNESDS_STOCK_ROM_CACHE2_SIZE=0"
        env["SNESDS_ARM7_CFLAGS"] = env.get("SNESDS_ARM7_CFLAGS", "") + " -DSNESDS_STOCK_PACKED_IR=1"
        env["SNESDS_LDFLAGS"] = (env.get("SNESDS_LDFLAGS", "") +
                               " -Oz -flto=8 -Wl,--defsym=snesds_stock_packed_ir=1,--print-memory-usage")
    return env


def link_arm9(work, env, *, link_only, scene_sizing):
    # Reference images and provisional scene slots can exceed the boot
    # budget. The scene builder checks the final ELF after fitting slots.
    # Older library pins ignore this per-link setting.
    link_env = dict(env, SNESDS_ARM9_PROVISIONAL="1" if link_only or scene_sizing else "0")
    try:
        subprocess.run(["sh", "snesds/tools/build_arm9.sh"], cwd=work, env=link_env, check=True)
    except subprocess.CalledProcessError:
        log = work / "build/game/link.log"
        if log.is_file():
            print(log.read_text(), flush=True)
        raise


def pack(upstream, generated, work, jobs, stock, replay, embedded, apu_mode, resident_rom, hot_arm,
         fast_bus, shipping, block_trace, itcm, tuning, projection, tile0_repeat, native_commands, packed_asset, resident_ir, dual_screen, hybrid_ir=False, packed_speed=False, bank_fast_bus=None, dsp_hot_arm=False,
         hirom_fast=True, dsp_word_access=True, hdma_word_writes=True, thumb_size_executor=False,
         itcm_executor=False, hdma_plan=False, raster_spans=False, runtime_layout=None, video_mode="standard", link_only=False, generated_dsp_math=False, scene_sizing=False, race_lcd="single"):
    env = prepare_core(upstream, generated, work, stock=stock, apu_mode=apu_mode,
                       resident_rom=resident_rom, hot_arm=hot_arm, fast_bus=fast_bus, shipping=shipping,
                       block_trace=block_trace, itcm=itcm, tuning=tuning, projection=projection,
                       tile0_repeat=tile0_repeat, packed_asset=packed_asset, resident_ir=resident_ir,
                       dual_screen=dual_screen, hybrid_ir=hybrid_ir, bank_fast_bus=bank_fast_bus,
                       dsp_hot_arm=dsp_hot_arm, hirom_fast=hirom_fast, dsp_word_access=dsp_word_access,
                       hdma_word_writes=hdma_word_writes, itcm_executor=itcm_executor, hdma_plan=hdma_plan,
                       raster_spans=raster_spans, runtime_layout=runtime_layout, video_mode=video_mode,
                       generated_dsp_math=generated_dsp_math, race_lcd=race_lcd)
    # Only the embedded cartridge has been timed for speculative reads.
    if embedded and race_lcd == "dual":
        env["SNESDS_PORT_DEFS"] += " -DSMK_FINISH_PREFETCH=1"
    if thumb_size_executor and itcm_executor:
        raise ValueError("ITCM executor and Thumb size executor select different instruction sets")
    if thumb_size_executor and not resident_ir:
        raise ValueError("Thumb size executor requires resident packed IR")
    env["SMK_THUMB_SIZE_EXECUTOR"] = "1" if thumb_size_executor else "0"
    generated_hash = write_core_config(work, generated, env)

    def run(*command):
        subprocess.run(command, cwd=work, env=env, check=True)

    run("make", "-f", ROOT / "port/core.mk", f"-j{jobs}")
    link_arm9(work, env, link_only=link_only, scene_sizing=scene_sizing)
    if link_only:
        # This ELF is used only for its symbols, relocations and sizes.
        return
    run("sh", "snesds/tools/build_arm7.sh")
    # NitroFS needs a file table even for a cartridge that carries nothing.
    replay_file = replay or ("" if embedded else "/dev/null")
    run("sh", "snesds/tools/make_nds.sh", ROOT / "smk.sfc" if embedded else "", "", replay_file)
    cartridge = work / "build/game/snesds.nds"
    result = work / "SMKDS.nds"
    cartridge.replace(result)
    symbols = subprocess.check_output(
        ["arm-none-eabi-nm", "build/game/game.elf"], cwd=work, env=env, text=True
    ).splitlines()
    addresses = {fields[-1]: int(fields[0], 16)
                 for line in symbols if len(fields := line.split()) == 3}
    linked_names = {line.split()[-1] for line in symbols if line.strip()}
    upload = startup_upload_mode() if apu_mode == "upload" else "off"
    features = {
        "ram_mib": 4 if stock else 32,
        "packed_ir_bytes": packed_asset.stat().st_size if packed_asset else 0,
        "resident_ir": resident_ir,
        "hybrid_ir": hybrid_ir,
        "packed_speed": packed_speed,
        "native_short_runs": ((resident_ir or hybrid_ir) and "SNESRECOMP_COMPACT_NATIVE_SHORT_RUNS"
                              in (generated / "compact_v2.h").read_text()),
        "threaded_ir": (resident_ir or hybrid_ir) and "SR_COMPACT_RUN_CASE" in (generated / "compact_v2.c").read_text(),
        "arm9_profile": hot_arm,
        "fast_bus": fast_bus,
        "compact_shipping": shipping,
        "block_trace": block_trace,
        "tuning": tuning,  # legacy requested bundle; see generation/effective_policy for facts
        "ir_optimizations": (json.loads((generated / "ir-optimizations.json").read_text())
                             if (generated / "ir-optimizations.json").is_file() else {}),
        "itcm_objects": len(list((work / "build/game/itcm").glob("*.o"))),
        "itcm_bytes": addresses["__itcm_end"] - addresses["__itcm_start"],
        "mode7_tile0_repeat": tile0_repeat,
        "video_mode": video_mode,
        "race_lcd": race_lcd,
        "arm7_local_irq": env.get("SNESDS_ARM7_LOCAL_IRQ") == "1",
        "arm7_flags": env.get("SNESDS_ARM7_CFLAGS", "").split(),
        "video_flags": env["SNESDS_CFLAGS"].split(),
        "hardware_trace": "-DSNESDS_HW_TRACE=1" in env["SNESDS_CFLAGS"].split(),
        "native_dsp1_commands": native_commands,
        "generated_dsp_math": generated_dsp_math,
        "direct_dsp1_projection": linked_projection(addresses),
        "spc_mode": apu_mode,
        "startup_upload_mode": upload,
        "manual_startup_upload": check_linked_upload(upload, linked_names),
        "sound_delay": "SmkSoundDelay" in linked_names,
        "startup": "hardware_protocol",
        "rom_embedded": embedded,
        "rom_resident": resident_rom,
    }
    placement = generated / "race-layout.json"
    if placement.is_file():
        features["race_layout"] = json.loads(placement.read_text())
    if hybrid_ir:
        features["ir_cache_bytes"] = 112 * 1024
        features["rom_cache_bytes"] = 144 * 1024
    if resident_ir:
        reserved = (features["packed_ir_bytes"] + 8191) & ~8191
        features.update(ir_reserved_bytes=reserved, rom_cache_bytes=320 * 1024 - reserved)
    evidence = generation_evidence(generated)
    if evidence["projection_transaction_sites"] and not features["direct_dsp1_projection"]:
        raise ValueError("generated projection transactions have no linked runtime")
    report = {
        "schema_version": 2,
        "linked_memory": linked_memory((work / "build/game/link.log").read_text(), addresses),
        "effective_policy": effective_policy(env, bool(packed_asset), resident_ir, hybrid_ir, itcm),
        "generation": evidence,
        "itcm": itcm_report(symbols, env, features["itcm_bytes"]),
        "source_identity": {
            "runtime": source_identity(upstream / "snesrecomp-go/runtime"),
            "snesds": source_identity(upstream / "snesrecomp-nds"),
            "port": source_identity(ROOT / "port"),
            "build_tools": source_identity(Path(__file__).parent),
        },
        "override_values": {key: os.environ[key] for key in
            ("SNESDS_CFLAGS", "SNESDS_ARM7_CFLAGS", "SNESDS_LDFLAGS", "SNESDS_ITCM_LIST") if key in os.environ},
        "cartridge": result.name,
        "sha256": file_sha256(result),
        "generated_sha256": generated_hash,
        "replay_sha256": file_sha256(replay) if replay else None,
        "environment_overrides": [
            key for key in ("SNESDS_CFLAGS", "SNESDS_ARM7_CFLAGS", "SNESDS_LDFLAGS") if os.environ.get(key)
        ],
        "features": features,
    }
    result.with_suffix(".build.json").write_text(json.dumps(report, indent=2) + "\n")
    projection_status = "on" if features["direct_dsp1_projection"] else "off"
    print(f"SMK profile {work.name} | DSP-1 projection {projection_status} | "
          f"ITCM {features['itcm_bytes']} bytes | SPC {apu_mode}")
    print(result)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--upstream", type=Path, default=default_upstream(),
                        help="directory containing snesrecomp-go and snesrecomp-nds")
    parser.add_argument("--output", type=Path, default=ROOT / "build/nds")
    parser.add_argument("--generated", type=Path, help="reuse a generated tree that holds its funcs.h")
    parser.add_argument("--experimental-dsp1-hle", action="store_true",
                        help="generate the verified DSP-1 command math, including projection")
    parser.add_argument("--dsp1-native-commands", action=argparse.BooleanOptionalAction,
                        help="use proven native DSP-1 command phases (default with tuning)")
    parser.add_argument("--replay", type=Path, help="dense SNES-frame input recording for the cartridge")
    parser.add_argument("--embed-rom", action="store_true",
                        help="bundle the ROM in NitroFS for local testing")
    memory = parser.add_mutually_exclusive_group()
    memory.add_argument("--diagnostic32", action="store_true", help="use expanded emulator RAM (default)")
    parser.add_argument("--link-only", action="store_true", help=argparse.SUPPRESS)
    memory.add_argument("--stock", action="store_true", help="try the experimental 4 MiB link")
    parser.add_argument("--packed-ir", action="store_true",
                        help="experiment with file-backed compact records and size LTO on stock RAM")
    parser.add_argument("--resident-ir", action="store_true",
                        help="load every packed record once and use direct pointers (experimental stock profile)")
    parser.add_argument("--packed-speed", action=argparse.BooleanOptionalAction,
                        help="combine packed instructions and inline dispatch (default for graph-selected resident IR)")
    parser.add_argument("--graph-race", action="store_true",
                        help="select native race blocks from the IR graph and page cold IR "
                             "unless --resident-ir is used (requires --stock --packed-ir)")
    parser.add_argument("--apu-mode", choices=("off", "polls", "upload"),
                        help="SPC port batching (default: startup upload on 32 MiB and packed builds, off on other stock builds)")
    parser.add_argument("--resident-rom", action=argparse.BooleanOptionalAction,
                        help="keep the 512 KiB ROM whole in RAM instead of paging it from the card")
    parser.add_argument("--hot-arm", type=int, choices=(0, 1, 2),
                        help="1: build the bus, call helpers, PPU and DSP-1 program as ARM -O2 "
                             "code; 2: build everything that way")
    parser.add_argument("--fast-bus", type=int, choices=(0, 1, 2), default=2,
                        help="1: bank-zero memory accesses use their own, smaller entry points; "
                             "2: the shared operations also read low RAM and ROM inline")
    parser.add_argument("--shipping", action=argparse.BooleanOptionalAction, default=True,
                        help="generate with the compact shipping profile: no entry or call-site "
                             "diagnostics, direct WRAM stores")
    parser.add_argument("--no-itcm", action="store_true",
                        help="link the hot runtime functions in main RAM, not ITCM")
    parser.add_argument("--block-trace", choices=("ring", "latest"), default="latest",
                        help="latest: record only the running block, not a history of 64")
    parser.add_argument("--tuning", action=argparse.BooleanOptionalAction,
                        help="inline profiled helpers and lower verified DSP-1 calls (default on 32 MiB)")
    parser.add_argument("--native-hotpaths", action=argparse.BooleanOptionalAction,
                        help="specialize native compact blocks independently of legacy helper inlining")
    parser.add_argument("--inline-helpers", action=argparse.BooleanOptionalAction,
                        help="force the legacy helper list inline independently of other tuning")
    parser.add_argument("--bank-fast-bus", type=int, choices=(1, 2),
                        help="generated bank access policy, independent of --tuning")
    parser.add_argument("--dsp-hot-arm", action=argparse.BooleanOptionalAction, default=False,
                        help="compile the DSP C++ wrapper as ARM O2 (size experiment)")
    parser.add_argument("--hirom-fast", action=argparse.BooleanOptionalAction, default=True,
                        help="verified HiROM mapping for resident or paged ROM")
    parser.add_argument("--dsp-word-access", action=argparse.BooleanOptionalAction, default=True,
                        help="guarded paired DSP byte transfers, independent of ROM storage")
    parser.add_argument("--hdma-word-writes", action=argparse.BooleanOptionalAction, default=True,
                        help="guarded register pairs, independent of ROM storage")
    parser.add_argument("--tuned-ir", action="store_true",
                        help="experimental: specialize and fuse IR before native/packed placement")
    parser.add_argument("--projection-ir", action="store_true",
                        help="experimental: lower guarded DSP-1 projection before packing")
    parser.add_argument("--tile0-repeat", action=argparse.BooleanOptionalAction,
                        help="draw the Mode 7 tile-zero backdrop (default on 32 MiB)")
    parser.add_argument("--dual-screen", action="store_true",
                        help="prototype: display each SNES race view on its own DS screen (32 MiB)")
    parser.add_argument("--variant", help="suffix for the build directory of a test build made "
                        "with SNESDS_CFLAGS or SNESDS_LDFLAGS in the environment")
    parser.add_argument("--jobs", type=int, default=8)
    args = parser.parse_args()
    hybrid_ir = args.graph_race and not args.resident_ir
    if args.variant and "/" in args.variant:
        parser.error("--variant must be a name, not a path")
    upstream, output = args.upstream.resolve(), prepare_output(parser, args.output)
    require_libraries(parser, upstream)
    resident_rom = args.resident_rom if args.resident_rom is not None else not args.stock
    default_hot_arm = 1 if args.stock else 2
    if args.packed_ir and not (args.resident_ir or hybrid_ir):
        default_hot_arm = 0
    hot_arm = args.hot_arm if args.hot_arm is not None else default_hot_arm
    use_itcm = not args.no_itcm and (not args.packed_ir or args.resident_ir or hybrid_ir)
    tuning = args.tuning if args.tuning is not None else args.shipping and not args.stock
    native_hotpaths = tuning if args.native_hotpaths is None else args.native_hotpaths
    inline_helpers = tuning if args.inline_helpers is None else args.inline_helpers
    tile0_repeat = args.tile0_repeat if args.tile0_repeat is not None else not args.stock
    if args.dual_screen and args.stock:
        parser.error("--dual-screen requires the expanded-memory profile; stock audio owns the sub-screen VRAM bank")
    if args.graph_race and not (args.stock and args.packed_ir):
        parser.error("--graph-race requires --stock --packed-ir")
    if args.packed_speed is None:
        args.packed_speed = args.graph_race and args.resident_ir
        if args.generated and args.resident_ir:
            header = args.generated / "compact_v2.h"
            if header.is_file():
                args.packed_speed = "#define SNESRECOMP_COMPACT_PACKED_PAIRS 1" in header.read_text()
    if args.packed_speed and not args.resident_ir:
        parser.error("--packed-speed requires --resident-ir")
    if args.resident_ir and not args.packed_ir:
        parser.error("--resident-ir requires --packed-ir")
    if args.packed_ir and (not args.stock or not args.shipping or resident_rom):
        parser.error("--packed-ir requires --stock with shipping code and paged ROM")
    if args.packed_ir and (hot_arm == 2 or tuning):
        parser.error("--packed-ir supports --hot-arm 0 or 1 and requires tuning off")
    if args.generated and (args.native_hotpaths is not None or args.inline_helpers is not None):
        parser.error("generation tuning options require regeneration; omit --generated")
    if (tuning or native_hotpaths or inline_helpers) and not args.shipping:
        parser.error("--tuning requires the shipping profile")
    if (args.tuned_ir or args.projection_ir) and (args.generated or not args.shipping):
        parser.error("IR optimizations require regeneration with the shipping profile")
    if args.projection_ir and args.dsp1_native_commands is False:
        parser.error("--projection-ir requires native DSP-1 commands")
    rom, firmware = ROOT / "smk.sfc", ROOT / "dsp1.bin"
    if not rom.is_file() or sha256(rom.read_bytes()).hexdigest() != ROM_DIGEST:
        parser.error(f"expected the headerless USA v1.0 ROM at {rom}")
    if not firmware.is_file() or sha256(firmware.read_bytes()).hexdigest() != FIRMWARE_DIGEST:
        parser.error(f"expected the DSP-1 firmware dump at {firmware}")
    if args.generated and args.dsp1_native_commands is not None:
        parser.error("--dsp1-native-commands requires regeneration; omit --generated")
    if args.experimental_dsp1_hle and (args.generated or args.dsp1_native_commands is False):
        parser.error("--experimental-dsp1-hle requires fresh generation with native commands")
    native_commands = args.dsp1_native_commands
    if native_commands is None:
        native_commands = tuning or args.resident_ir or hybrid_ir or args.projection_ir or args.experimental_dsp1_hle
    apu_mode = args.apu_mode or ("off" if args.stock and not args.packed_ir else "upload")
    if args.jobs < 1:
        parser.error("--jobs must be positive")
    replay = args.replay.resolve() if args.replay else None
    if replay and not replay.is_file():
        parser.error("--replay must name a dense replay file")
    output.mkdir(parents=True, exist_ok=True)
    generated_name = ("generated-tuned" if tuning else
                      "generated-shipping" if args.shipping else "generated")
    if native_commands:
        generated_name += "-hle-dsp1" if args.experimental_dsp1_hle else "-native-dsp1"
    if args.packed_ir:
        generated_name += "-resident-ir" if args.resident_ir else "-packed-ir"
    if args.graph_race:
        generated_name += "-graph-race"
    if args.packed_speed:
        generated_name += "-packed-speed"
    if args.tuned_ir:
        generated_name += "-tuned-ir"
    if args.projection_ir:
        generated_name += "-projection-ir"
    if native_hotpaths != tuning:
        generated_name += "-native-hotpaths" if native_hotpaths else "-no-native-hotpaths"
    if inline_helpers != tuning:
        generated_name += "-inline-helpers" if inline_helpers else "-no-inline-helpers"
    generated = args.generated.resolve() if args.generated else output / generated_name
    projection = False
    if args.generated:
        if not (generated / "funcs.h").is_file():
            parser.error("--generated must have the matching funcs.h")
        if args.graph_race and not (generated / "race-layout.json").is_file():
            parser.error("--graph-race requires a matching generated race layout")
        dsp_program = generated / "dsp1_program.c"
        native_commands = dsp_program.is_file() and "static void NativePhase" in dsp_program.read_text()
    else:
        generate(upstream, generated, args.jobs, args.shipping, tuning,
                 dsp1_native_commands=native_commands, packed_ir=args.packed_ir,
                 dsp1_hle=args.experimental_dsp1_hle,
                 native_short_runs=args.resident_ir or hybrid_ir, graph_race=args.graph_race,
                 hybrid_ir=hybrid_ir, packed_speed=args.packed_speed,
                 tuned_ir=args.tuned_ir, projection_ir=args.projection_ir, native_hotpaths=native_hotpaths)
        if tuning:
            if not args.projection_ir:
                projection = optimize_projection(generated)
        if inline_helpers:
            inline_hot_helpers(generated, ROOT / "port/inline_hot.txt")
        provenance = json.loads((generated / "ir-optimizations.json").read_text())
        provenance["legacy_helper_inlining"] = inline_helpers
        (generated / "ir-optimizations.json").write_text(json.dumps(provenance, indent=2)+"\n")
    packed_asset = None
    if args.packed_ir:
        assets = generated / "packed-assets"
        if not args.generated:
            shutil.rmtree(assets, ignore_errors=True)
            subprocess.run(["sh", upstream / "snesrecomp-nds/tools/snesds", "pack-ir",
                            generated, assets,
                            *(["--resident-image"] if args.resident_ir else []),
                            *(["--direct-hot", "--hot-records", generated / "race-preload.txt"]
                              if hybrid_ir else [])], check=True)
        records = list(assets.glob("ir-*.bin"))
        compact_header = (generated / "compact_v2.h").read_text()
        if any((f"#define {flag} 1" in compact_header) != args.packed_speed for flag in
               ("SNESRECOMP_COMPACT_PACKED_PAIRS", "SNESRECOMP_COMPACT_INLINE_PACKED_DISPATCH")):
            parser.error("packed speed setting mismatched; regenerate without --generated")
        if (len(records) != 1 or f'nitro:/{records[0].name}' not in compact_header
                or ("#define SNESDS_PACKED_IR_IS_RESIDENT 1" in compact_header) != args.resident_ir
                or ("#define SNESDS_PACKED_IR_IS_HYBRID 1" in compact_header) != hybrid_ir):
            parser.error("packed IR asset or layout mismatched; regenerate without --generated")
        packed_asset = records[0]
    if apu_mode == "upload":
        if args.generated:
            evidence = generation_evidence(generated)
            offer = evidence["startup_upload_offer"]
        else:
            upload_units = list(generated.glob("bank81*_v2.c")) + [generated / "compact_v2.c"]
            offer = startup_upload_kind("\n".join(path.read_text() for path in upload_units if path.is_file()))
        if not offer:
            if not args.generated or args.apu_mode is not None or startup_upload_mode() != "manual":
                parser.error("startup upload hook missing; regenerate with the current compiler")
            print("Existing generated code lacks the startup upload hook. Using individual SPC accesses.")
            apu_mode = "off"
        elif args.generated:
            check_startup_upload(startup_upload_mode(), offer, evidence["requested_passes"] or {})

    if args.projection_ir and not uses_projection(generated):
        parser.error("requested DSP projection produced no lowered sites")

    # A supplied tree is reused verbatim. Link the specialisation if that
    # tree was already lowered by a previous tuned build.
    projection = uses_projection(generated)
    mode = "stock" if args.stock else "diagnostic32"
    if apu_mode != "off":
        mode += "-apu-" + apu_mode
    if resident_rom:
        mode += "-resident"
    if hot_arm:
        mode += "-arm" + ("" if hot_arm == 1 else str(hot_arm))
    if args.fast_bus:
        mode += f"-bus{args.fast_bus}"
    if args.shipping:
        mode += "-shipping"
    if args.block_trace != "ring":
        mode += "-" + args.block_trace
    if not use_itcm:
        mode += "-noitcm"
    if args.packed_ir:
        mode += "-resident-ir" if args.resident_ir else "-packed-ir"
    if args.graph_race:
        mode += "-graph-race"
    if args.packed_speed:
        mode += "-packed-speed"
    if tuning:
        mode += "-tuned"
    if args.tuned_ir:
        mode += "-tuned-ir"
    if args.projection_ir:
        mode += "-projection-ir"
    if tile0_repeat:
        mode += "-tile0"
    if native_commands:
        mode += "-native-dsp1"
    if args.embed_rom:
        mode += "-embedded"
    if args.dual_screen:
        mode += "-dual-screen"
    for key in ("native_hotpaths", "inline_helpers", "bank_fast_bus", "dsp_hot_arm",
                "hirom_fast", "dsp_word_access", "hdma_word_writes"):
        value = getattr(args, key)
        if value is None or (key == "dsp_hot_arm" and not value):
            continue
        if key in ("hirom_fast", "dsp_word_access", "hdma_word_writes") and value:
            continue
        mode += "-" + ("" if value else "no-") + key.replace("_", "-")
        if key == "bank_fast_bus":
            mode += str(value)
    if args.variant:
        mode += "-" + args.variant
    pack(upstream, generated, output / mode, args.jobs, stock=args.stock,
         replay=replay, embedded=args.embed_rom, apu_mode=apu_mode,
         resident_rom=resident_rom, hot_arm=hot_arm, fast_bus=args.fast_bus,
         shipping=args.shipping, block_trace=args.block_trace, itcm=use_itcm,
         tuning=tuning, projection=projection, tile0_repeat=tile0_repeat,
         native_commands=native_commands, packed_asset=packed_asset, resident_ir=args.resident_ir,
         dual_screen=args.dual_screen, hybrid_ir=hybrid_ir, packed_speed=args.packed_speed,
         bank_fast_bus=args.bank_fast_bus, dsp_hot_arm=args.dsp_hot_arm,
         hirom_fast=args.hirom_fast, dsp_word_access=args.dsp_word_access,
         hdma_word_writes=args.hdma_word_writes, link_only=args.link_only)


if __name__ == "__main__":
    main()
