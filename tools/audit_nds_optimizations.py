"""Read-only compiler-setting probes; no regeneration, compilation, or ROM output.

Run with Python 3 from any directory. This audits representative pack() inputs,
not arbitrary CLI invocations. Presets are listed in the resulting JSON.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shlex
import subprocess
from nds_paths import scratch_dir
from unittest.mock import patch

import build_nds
from build_scene_nds import parse_scene_args

GAME = Path(__file__).resolve().parents[1]
parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--upstream', type=Path, default=build_nds.default_upstream())
args = parser.parse_args()
UPSTREAM = args.upstream.resolve()

class Captured(Exception):
    pass

sources = [GAME/'tools/build_nds.py', GAME/'tools/build_scene_nds.py', GAME/'port/core.mk',
           UPSTREAM/'snesrecomp-nds/tools/env.sh',
           UPSTREAM/'snesrecomp-nds/include/snesds_runtime_config.h',
           UPSTREAM/'snesrecomp-go/runtime/include/snesrecomp/runtime_config.h']
result = dict(method='pack() environment captured before compilation; make -n and GCC preprocessing only',
              source_sha256={str(p):hashlib.sha256(p.read_bytes()).hexdigest() for p in sources}, profiles={})
base = dict(jobs=1, stock=False, replay=None, embedded=False, apu_mode='upload',
            resident_rom=True, hot_arm=2, fast_bus=2, shipping=True, block_trace='latest',
            itcm=True, tuning=True, projection=True, tile0_repeat=True, native_commands=True,
            resident_ir=False, dual_screen=False, hybrid_ir=False, packed_speed=False)
stock = dict(stock=True, resident_rom=False, hot_arm=1, tuning=False, projection=False, tile0_repeat=False)
_, scene = parse_scene_args([])
presets = {
    'stock_scene_default': (dict(base, **dict(stock, projection=True, tile0_repeat=scene.tile0_repeat), resident_ir=True, packed_speed=True,
                                 bank_fast_bus=scene.bank_fast_bus, dsp_hot_arm=scene.dsp_hot_arm,
                                 itcm_executor=scene.experimental_itcm_executor, hdma_plan=scene.experimental_hdma_plan,
                                 raster_spans=scene.experimental_raster_spans, runtime_layout=scene.experimental_runtime_layout,
                                 video_mode=scene.video_mode), True),
    'native32_default': (base, False),
    'native32_streamed': (dict(base, resident_rom=False), False),
    'stock_native_attempt': (dict(base, **stock, apu_mode='off', native_commands=False), False),
    'stock_file_packed': (dict(base, **dict(stock, hot_arm=0, itcm=False), native_commands=False), True),
    'stock_resident_graph': (dict(base, **stock, resident_ir=True, packed_speed=True), True),
    'stock_hybrid_graph': (dict(base, **stock, hybrid_ir=True), True),
    'stock_scene_restored': (dict(base, **dict(stock, projection=True), resident_ir=True, packed_speed=True,
                                  bank_fast_bus=2, dsp_hot_arm=True), True),
    'stock_scene_fastpaths_off': (dict(base, **stock, resident_ir=True, packed_speed=True,
                                      hirom_fast=False, dsp_word_access=False, hdma_word_writes=False), True),
    'stock_scene_ir_projection': (dict(base, **dict(stock, projection=True), resident_ir=True, packed_speed=True), True),
}
# Eliminate inherited test overrides so these are controlled source-default probes.
clean = {k:v for k,v in os.environ.items() if not k.startswith(('SMK_', 'SNESDS_', 'SNESRECOMP_', 'MAKEFLAGS', 'MFLAGS'))}
with scratch_dir(prefix='smk-opt-census-') as temp, patch.dict(os.environ, clean, clear=True):
    root = Path(temp)
    gen = root/'generated'; gen.mkdir()
    for name in ('compact_v2.c', 'bank80_v2.c', 'dsp1_program.c'):
        (gen/name).touch()
    asset = root/'placeholder.bin'
    with asset.open('wb') as f: f.truncate(120282)
    for name, (options, packed) in presets.items():
        work = root/name
        captured = {}
        def capture(work, generated, env):
            captured.update(env)
            raise Captured()
        with patch.object(build_nds, 'write_core_config', capture):
            try:
                build_nds.pack(UPSTREAM, gen, work, packed_asset=asset if packed else None, **options)
            except Captured:
                pass
        assert captured
        if name == 'stock_scene_default' and scene.fit:
            # The sizing link offers all tagged routines to fit. Simulate
            # its empty header before probing the shared configuration.
            (work/'fit.h').write_text('')
            (work/'trial.h').write_text(f'#define SNESDS_FIT_HEADER "{work / "fit.h"}"\n')
            captured['SNESDS_RUNTIME_DEFS'] = '-include trial.h ' + captured['SNESDS_RUNTIME_DEFS']
        keys = ('SNESDS_RUNTIME_DEFS','SNESDS_CFLAGS','SNESDS_ARM7_CFLAGS','SNESDS_ARM7_LOCAL_IRQ','SNESDS_PORT_DEFS','SNESDS_LDFLAGS','SNESDS_NO_ITCM',
                'SNESDS_ITCM_LIST','SNESDS_PACKED_RECORD_OPTS','SMK_HOT_ARM','SMK_FAST_BUS',
                'SMK_FAST_BANKS','SMK_STOCK_SIZE','SMK_DIRECT_PROJECTION','SNESDS_ROM_PAGING',
                'SMK_BANK_FAST_BUS','SMK_DSP_HOT_ARM','SMK_HIROM_FAST','SMK_DSP_WORD_ACCESS','SMK_HDMA_WORD_WRITES')
        row = dict(pack_inputs=options, packed_asset=packed,
                   environment={k:captured.get(k) for k in keys}, translation_units={})
        targets = {'bank':'build/core/gen/bank80_v2.o', 'compact':'build/core/gen/compact_v2.o',
                   'dsp_program':'build/core/gen/dsp1_program.o', 'cpu_state':'build/core/rt/src/core/cpu_state.o',
                   'scanout':'build/core/rt/src/runner/runner_ppu_services.o',
                   'dsp_unit':'build/core/rt/src/snes/dsp1_unit.o'}
        for unit, target in targets.items():
            out = subprocess.check_output(['make','-Bn','-f',str(GAME/'port/core.mk'),target],cwd=work,env=captured,text=True)
            lines = [l for l in out.splitlines() if l.startswith(('arm-none-eabi-gcc ', 'arm-none-eabi-g++ '))]
            assert len(lines)==1, lines
            command = shlex.split(lines[0]); flags=[]; i=1
            while i<len(command):
                if command[i] in ('-c','-o'): i+=2; continue
                if command[i] in ('-MMD','-MP'): i+=1; continue
                flags.append(command[i]); i+=1
            lang = 'c++' if command[0].endswith('g++') else 'c'
            pre = subprocess.run([command[0],*flags,'-dM','-E','-x',lang,'-'],input='#include "snesds_shared.h"\n',
                                 cwd=work,env=captured,text=True,capture_output=True,check=True)
            macros={}
            for line in pre.stdout.splitlines():
                parts=line.split(maxsplit=2)
                if len(parts)==3 and (parts[1].startswith(('SNESRECOMP_', 'SNESDS_')) or parts[1] in ('__thumb__','__OPTIMIZE_SIZE__','__OPTIMIZE__')):
                    macros[parts[1]]=parts[2]
            # Assert effective definitions, not only high-level requested flags.
            expected_bus = captured['SMK_BANK_FAST_BUS'] if unit in ('bank','dsp_program') else captured['SMK_FAST_BUS']
            assert macros['SNESRECOMP_FAST_BUS']==expected_bus, (name,unit,'fast bus')
            for macro,key in [('SNESRECOMP_FAST_BUS_DSP1_WORDS','SMK_DSP_WORD_ACCESS'),
                              ('SNESRECOMP_HDMA_WORD_WRITES','SMK_HDMA_WORD_WRITES')]:
                assert macros[macro]==captured[key], (name,unit,macro)
            # These features share a linker budget with the stock scene preset.
            fast_resident = name in ('stock_scene_default', 'stock_scene_restored')
            assert (macros.get('SNESDS_FAST_RESIDENT') == '1') == fast_resident, (name, unit)
            for feature in ('SNESRECOMP_ROM_WORD_ACCESS', 'SNESRECOMP_HDMA_REPEAT_FAST'):
                assert macros[feature] == str(int(fast_resident)), (name, unit, feature)
            if fast_resident:
                assert '.dtcm.dispatch' in macros['SNESRECOMP_COMPACT_DISPATCH_ATTRIBUTES'], (name, unit)
            wants_hirom = captured['SMK_HIROM_FAST']=='1' and expected_bus=='2' and unit!='dsp_unit'
            assert ('SNESRECOMP_FAST_BUS_HIROM_SIZE' in macros)==wants_hirom, (name,unit,'HiROM')
            if unit=='dsp_unit' and (captured['SMK_HOT_ARM']=='2' or captured['SMK_DSP_HOT_ARM']=='1'):
                assert '__thumb__' not in macros, (name,unit,'DSP ARM')
            row['translation_units'][unit]=dict(command=lines[0], macros=macros)
        if name.startswith('stock_scene'):
            page_flags = subprocess.check_output(['make', '-s', '-f', str(GAME/'port/core.mk'), 'scene-flags'],
                                                 cwd=work, env=captured, text=True).splitlines()
            assert '-Os' in page_flags and '-mthumb' in page_flags
            assert not any(f.startswith(('-flto','-Oz','-DSNESDS_LTO_ITCM=')) for f in page_flags)
            page_defs = subprocess.run(['arm-none-eabi-gcc', *page_flags, '-dM', '-E', '-x', 'c', '-'],
                                       input='#include "snesds_shared.h"\n', cwd=work, env=captured,
                                       text=True, capture_output=True, check=True).stdout
            page_macros = {parts[1]:parts[2] for line in page_defs.splitlines()
                           if len(parts:=line.split(maxsplit=2)) == 3}
            resident = row['translation_units']['bank']['macros']
            # Overlays have no LTO, so they cannot own ITCM sections. The
            # resident executor alone gets shared bus accessors and fast DSP.
            local = {'SNESDS_LTO_ITCM', 'SNESRECOMP_HOT_CODE(name)'}
            if name == 'stock_scene_default':
                dsp = 'SNESRECOMP_HOT_DSP1_MATH(name)'
                state = 'SNESRECOMP_DSP1_FAST_STORAGE'
                bus = 'SNESRECOMP_SHARED_BUS'
                assert resident[dsp] == ('SNESDS_PLACE(name)' if scene.fit else 'SNESRECOMP_HOT_TRANSFER(name)')
                assert '.itcm.dsp1_state' in resident[state] and resident[bus] == '1'
                assert dsp not in page_macros and state not in page_macros and page_macros[bus] == '0'
                local.update((dsp, state, bus))
            for key, value in resident.items():
                if key.startswith(('SNESRECOMP_', 'SNESDS_')) and key not in local:
                    assert page_macros.get(key)==value, (name, 'scene', key, value, page_macros.get(key))
            row['scene_flags'] = page_flags
        result['profiles'][name]=row
# Paths to already-removed scratch are labeled rather than pretending to be reusable.
text=json.dumps(result,indent=2,sort_keys=True).replace(str(root),'<temporary-probe>')
print(text)
