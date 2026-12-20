"""Build the 4 MiB SMK cartridge with graph-directed Thumb overlays."""
import argparse
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from nds_paths import prepare_output, scratch_dir

import build_nds
import dsp1_math
from nds_build_manifest import check_course_dispatch, check_no_game_hooks, check_race_hle, validate_scene_generation

GAME = build_nds.ROOT
ROOTS = {0x8080BA: 'title', 0x8080DE: 'results', 0x808190: 'menu'}
SLOT_COUNT = 3
# Bound the ARM primary executor to fit alongside the shared ITCM helpers.
# IDs 0 and 1 are reserved. The compiler ranks the rest by static frequency.
ITCM_HANDLER_COUNT = 130
# A 352-byte gap in the DTCM data area fits 86 pointers with 8 bytes to
# spare. The linker and the address checks below guard both TCM limits.
DTCM_SECONDARY_COUNT = 86
SLOT_BYTES = 24 * 1024  # maximum per slot, including on the sizing link
SCENE_END = 0x0234e000  # start of the packed-IR audio reservation
# Allow room beyond the declared boot allocations for file streams, the
# replay reader and allocator growth. The final page linker checks each slot.
HEAP_MARGIN = 12 * 1024
TARGET_BYTES = 14000


def run(*cmd, **kwargs):
    return subprocess.run(cmd, check=True, **kwargs)


def symbols(elf):
    names={}
    for line in subprocess.check_output(['arm-none-eabi-nm','-n','-S',elf],text=True).splitlines():
        fields=line.split()
        if len(fields)==4:
            addr,size,kind,name=fields
            names[name]=(int(addr,16),int(size,16),kind)
        elif len(fields)==3:
            addr,kind,name=fields
            names[name]=(int(addr,16),0,kind)
    return names


PAGE_ENTRY = 'SnesDs_CodeBody_'
C_TOKEN = re.compile(r'(?s)/\*.*?\*/|//[^\n]*|"(?:\\.|[^"\\])*"|\b[A-Za-z_]\w*\b')


def index_banks(shared, directory):
    """Use the DS tool's C boundaries. Latin-1 keeps Go's byte offsets exact."""
    entries = json.loads(subprocess.check_output([
        'sh', shared/'tools/snesds', 'code-pages', 'index', '--full', directory]))
    original, definitions = {}, {}
    for row in entries:
        name, filename = row['name'], row['file']
        if filename not in original:
            original[filename] = (directory/filename).read_bytes().decode('latin1')
        start, end = row['start'], row['end']
        definitions[name] = filename, start, end, 'sr_region_cold_' in original[filename][start:end]
    if not definitions:
        raise ValueError('No generated functions found for scene paging')
    return original, definitions


def partition(report, definitions, sizes, target, title_sizes=None):
    by_pc=defaultdict(list)
    for r in report['routines']:
        name=r['symbol']
        if name in definitions and name in sizes and sizes[name][1]>=40:
            # Registry entry veneers in the common dispatch range, HLE guards
            # and shared body wrappers can be cheaper to keep resident.
            if r['pc']<0x808200 or r.get('boundary') or r.get('shared_body_owner_pc'):
                continue
            by_pc[r['pc']].append(name)
    pages=[]
    for placement in report['placement_hints']['groups']:
        root=int(placement['name'].split('-')[-1],16)
        if root not in ROOTS:
            continue
        names=[name for pc in placement['entries'] for name in by_pc[pc]]
        names.sort(key=lambda n:(definitions[n][0],n))
        if root == 0x8080BA and title_sizes:
            bins = [[] for _ in range(SLOT_COUNT)]
            used = [12] * SLOT_COUNT
            for name in sorted(names, key=lambda name:(-title_sizes[name], name)):
                i = min(range(SLOT_COUNT), key=used.__getitem__)
                bins[i].append(name)
                used[i] += ((title_sizes[name]+3)&~3)+4
            if max(used) >= SLOT_BYTES:
                raise ValueError(f'Title bodies exceed the three code slots: {used}')
            for group in bins:
                group.sort(key=lambda name:(definitions[name][0],name))
                pages.append((ROOTS[root],group))
            continue
        page=[]
        predicted=12
        for name in names:
            # A unit may own local outlined bodies as well as its ELF entry.
            local_cost=160 if definitions[name][3] else 0
            cost=sizes[name][1]+4+local_cost
            if cost>target:
                continue
            if page and predicted+cost>target:
                pages.append((ROOTS[root],page))
                page=[]
                predicted=12
            page.append(name)
            predicted+=cost
        if page:
            pages.append((ROOTS[root],page))
    return pages


def partition_files(pages, original, definitions, dest, objdir):
    bodies = defaultdict(list)
    for name, (file, start, end, _) in definitions.items():
        bodies[file].append((start, end, name))
    replacements=defaultdict(list)
    manifest=[]
    for page,(group, names) in enumerate(pages):
        files=defaultdict(set)
        for ordinal,name in enumerate(names):
            filename,start,end,_=definitions[name]
            files[filename].add(name)
            stub=f'RecompReturn {name}(CpuState *cpu) {{\n    return SmkSceneInvoke(cpu, {page}u, {ordinal}u);\n}}'
            replacements[filename].append((start,end,stub))
        objects=[]
        entries=[PAGE_ENTRY+name for name in names]
        for ordinal,(filename,selected) in enumerate(sorted(files.items())):
            content=original[filename]
            edits=[]
            all_bodies=sorted(bodies[filename])
            prototypes=''.join(f'RecompReturn {name}(CpuState *cpu);\n' for _, _, name in all_bodies)
            prototypes+=''.join(f'RecompReturn {PAGE_ENTRY+name}(CpuState *cpu);\n'
                                for name in sorted(selected))
            for start, end, name in all_bodies:
                # Keep local static definitions exactly as in the original TU.
                # The page linker discards helpers unreachable from its entries.
                # Address-taking expressions continue through resident stubs.
                replacement=''
                if name in selected:
                    body=content[start:end]
                    body=C_TOKEN.sub(lambda match: PAGE_ENTRY+match[0]
                        if match[0] in selected and re.match(r'\s*\(',body[match.end():]) else match[0],body)
                    replacement=body
                edits.append((start,end,replacement))
            for a,b,replacement in reversed(edits):
                content=content[:a]+replacement+content[b:]
            marker='#include "compact_v2.h"\n'
            if content.count(marker)!=1:
                raise ValueError(f'expected compact header in {filename}')
            content=content.replace(marker,marker+'\n'+prototypes,1)
            stem=f'scene_{page}_{ordinal}'
            (objdir/(stem+'.c')).write_text(content,encoding='latin1')
            objects.append(stem+'.o')
        manifest.append(dict(entries=entries,objects=objects))
    for filename,edits in replacements.items():
        text=original[filename]
        for a,b,stub in sorted(edits,reverse=True):
            text=text[:a]+stub+text[b:]
        marker='#include "snesrecomp/game/generated_support.h"\n'
        assert text.count(marker)==1
        (dest/filename).write_text(text.replace(marker,marker+
            'RecompReturn SmkSceneInvoke(CpuState *, unsigned, unsigned);\n'),encoding='latin1')
    return manifest


def scene_memory_layout(text, reservation, dtcm_stack):
    """Reserve the overlays and optionally split the ROM cache for the replay stack."""
    heap_limit = 'SNESDS_SHARED_ARM7' if dtcm_stack else 'SNESDS_STOCK_ROM_CACHE2_ADDR'
    changes = {
        '#define SNESDS_STOCK_HEAP_END SNESDS_STOCK_ROM_CACHE2_ADDR':
            f'#define SNESDS_STOCK_HEAP_END ({heap_limit} - {reservation}u)',
    }
    if dtcm_stack:
        # Only the scratch copy of the resident-IR profile changes. Retain the
        # same number of ROM slots and the full 48 KiB game stack allocation.
        changes['#define SNESDS_STOCK_ROM_CACHE_SIZE (320u * 1024u - SNESDS_STOCK_IR_CACHE_SIZE)'] = """
#if SNESDS_STOCK_ROM_CACHE2_SIZE || SNESDS_STOCK_IR_CACHE_SIZE > (280u * 1024u)
#error Incompatible cache layout for the DTCM stack probe
#endif
#define SMK_DTCM_STACK_PROBE 1
#undef SNESDS_STOCK_ROM_CACHE2_ADDR
#undef SNESDS_STOCK_ROM_CACHE2_SIZE
#define SNESDS_STOCK_ROM_CACHE2_ADDR 0x023f4000u
#define SNESDS_STOCK_ROM_CACHE2_SIZE (32u * 1024u)
#define SNESDS_STOCK_ROM_CACHE_SIZE (288u * 1024u - SNESDS_STOCK_IR_CACHE_SIZE)"""
    for original, replacement in changes.items():
        if text.count(original) != 1:
            raise ValueError(f'Unexpected stock memory layout at {original}')
        text = text.replace(original, replacement)
    return text, heap_limit


def scene_slot_capacity(linked):
    """Keep the full slots when possible. Round down in whole KiB per slot."""
    parts = {name: value for name, (value, _, kind) in linked.items()
             if kind == 'A' and name.startswith('__snesds_boot_heap_')}
    for part in ('runtime', 'smk_sram'):
        if not parts.get('__snesds_boot_heap_' + part):
            raise ValueError(f'Missing boot heap declaration for {part}')
    budget = SCENE_END - linked['__end__'][0] - sum(parts.values()) - HEAP_MARGIN
    capacity = min(SLOT_BYTES, budget // (SLOT_COUNT * 1024) * 1024)
    if capacity <= 0:
        raise ValueError(f'No room for three scene slots after boot allocations ({budget} bytes)')
    return capacity


def check_scene_heap(linked, capacity, heap):
    """Check the actual linked limits before writing any overlay images."""
    origin = SCENE_END - SLOT_COUNT * capacity
    if (linked['__snesds_heap_limit'][0] != origin or
            heap['free'] != origin - linked['__end__'][0]):
        raise ValueError('Linked heap does not end at the first scene slot')
    spare = heap['free'] - heap['need']
    if spare < HEAP_MARGIN:
        raise ValueError(f'Scene build leaves {spare} bytes after boot, needs {HEAP_MARGIN}')
    return origin


def trial_environment():
    """Reference and sizing links only. The playable image always uses the real linker limits."""
    flags = os.environ.get('SNESDS_LDFLAGS', '') + ' -Wl,--noinhibit-exec'
    return dict(os.environ, SNESDS_LDFLAGS=flags.strip())


def plan_itcm(upstream, generated, trial, header):
    """The scene graph owns overlays. Use fit's ITCM plan for the resident image."""
    report = generated / 'program-report.json'
    game = trial / 'work/build/game'
    elf = game / 'game.elf'
    plan = json.loads(subprocess.check_output([
        'sh', upstream/'snesrecomp-nds/tools/snesds', 'fit', '--report', report,
        '--lib', elf, '--map', game/'game.map', '--elf', elf, '--cold-header', header,
        '--output', trial/'fit-pages.json', '--capacity', str(SLOT_BYTES)]))
    fast = plan['fast_memory']
    if fast['bytes'] > fast['capacity']:
        raise ValueError(f"Fit could not place the resident program in ITCM: {fast}")
    return dict(fast_memory=fast, report_sha256=build_nds.file_sha256(report),
                header_sha256=build_nds.file_sha256(header))


def build_pages(build, upstream, generated_src, reference, report, replay, jobs, title_sizes=None, bank_fast_bus=1, dsp_hot_arm=False,
                hirom_fast=True, dsp_word_access=True, hdma_word_writes=True, thumb_size_executor=False, executor_probe=False,
                dtcm_stack=False, itcm_executor=False, hdma_plan=False, raster_spans=False, code_placement=None,
                runtime_layout=None, video_mode='standard', tile0_repeat=False, race_lcd='single', embedded=True, trial=False, fit_header=None):
    header = (generated_src / 'compact_v2.h').read_text()
    separate_handlers = '#define SNESRECOMP_COMPACT_SECONDARY_CALLS 1' in header
    split_tables = '#define SNESRECOMP_COMPACT_SECONDARY_SPLIT ' in header
    source_shared = upstream / 'snesrecomp-nds'
    runtime = upstream / 'snesrecomp-go/runtime'
    tool = Path(os.environ.get('WONDERFUL_TOOLCHAIN') or '/opt/wonderful') / 'toolchain/gcc-arm-none-eabi/bin'
    os.environ['PATH'] = str(tool) + os.pathsep + os.environ['PATH']

    work_upstream = build / 'upstream'
    build.mkdir()
    project=build/'project'
    generated=build/'generated'
    objdir=build/'objects'
    project.mkdir()
    objdir.mkdir()
    shutil.copytree(GAME/'port',project/'port')
    (project/'smk.sfc').symlink_to(GAME/'smk.sfc')
    shutil.copytree(generated_src,generated)
    dsp1_math.install(generated / 'dsp1_program.c')

    shared=work_upstream/'snesrecomp-nds'
    shutil.copytree(source_shared, shared, ignore=shutil.ignore_patterns('.git', '.claude', 'build', '__pycache__'))
    (work_upstream/'snesrecomp-go').mkdir()
    (work_upstream/'snesrecomp-go/runtime').symlink_to(runtime)

    cold = set()
    if trial or fit_header:
        # Modify only this build's private header. The toolchain and both
        # submodules remain read-only. Both links offer fit the same helpers.
        header = shared/'include/smk_fit.h'
        header.write_text('' if trial else fit_header.read_text())
        cold = set(re.findall(r'^#define SNESDS_COLD_(\w+) ', header.read_text(), re.M))
        config = shared/'include/snesds_runtime_config.h'
        config.write_text('#define SNESDS_FIT_HEADER "smk_fit.h"\n' + config.read_text())

    shared_h = shared/'include/snesds_shared.h'
    template = shared_h.read_text()

    def reserve_slots(capacity):
        layout, limit = scene_memory_layout(template, SLOT_COUNT * capacity, dtcm_stack)
        shared_h.write_text(f'#define SMK_SLOT_BYTES {capacity}u\n' + layout)
        return limit

    slot_bytes = SLOT_BYTES
    heap_limit = reserve_slots(slot_bytes)

    original, definitions = index_banks(shared, generated_src)
    linked=symbols(reference)
    pages=partition(report,definitions,linked,TARGET_BYTES,title_sizes)
    stats=dict(entries=sum(len(ns) for _,ns in pages),
               estimated_linked_bytes=sum(sum(linked[n][1] for n in ns) for _,ns in pages),
               slot_bytes=SLOT_COUNT * slot_bytes,
               pages=[dict(group=group,entries=len(ns),estimated_bytes=sum(linked[n][1] for n in ns))
                      for group,ns in pages])
    print(json.dumps(stats),flush=True)
    (build/'plan.json').write_text(json.dumps(stats,indent=2)+'\n')
    manifest=partition_files(pages,original,definitions,generated,objdir)
    manifest_file=build/'manifest.json'
    manifest_file.write_text(json.dumps(manifest,indent=2))
    asset=next((generated/'packed-assets').glob('ir-*.bin'))

    work = build/'work'
    options = dict(stock=True, apu_mode='upload', generated_dsp_math=True,
                   resident_rom=False, hot_arm=1, fast_bus=2, shipping=True, block_trace='latest',
                   itcm=True, tuning=False, projection=build_nds.uses_projection(generated),
                   tile0_repeat=tile0_repeat or executor_probe, packed_asset=asset, resident_ir=True,
                   dual_screen=False, race_lcd=race_lcd, bank_fast_bus=bank_fast_bus,
                   dsp_hot_arm=dsp_hot_arm, hirom_fast=hirom_fast, dsp_word_access=dsp_word_access,
                   hdma_word_writes=hdma_word_writes, itcm_executor=itcm_executor, hdma_plan=hdma_plan,
                   raster_spans=raster_spans, runtime_layout=runtime_layout, video_mode=video_mode)
    build_nds.ROOT = project
    core_env = build_nds.prepare_core(work_upstream, generated, work, **options)
    flags = subprocess.check_output(['make', '-s', '-f', project/'port/core.mk', 'scene-flags'],
                                    cwd=work, env=core_env, text=True).splitlines()
    if executor_probe:
        from executor_probe import instrument, prepare, add_bindings
        instrument(shared)
        extra = prepare(generated, objdir, work, core_env, flags, report, asset)
        manifest.extend(extra)
        manifest_file.write_text(json.dumps(manifest, indent=2))
    def compile_obj(path):
        out=path.with_suffix('.o')
        run('arm-none-eabi-gcc',*flags,'-c',path,'-o',out,cwd=work,env=core_env)
        return out
    with ThreadPoolExecutor(jobs) as executor:
        objects=list(executor.map(compile_obj,sorted(objdir.glob('*.c'))))
    imports=set()
    # Run the linker on each cold subset before asking LTO for exports.
    # Only undefined symbols in sections retained by page entry roots are
    # imports, including the closures of in-file static outline helpers.
    for i,page in enumerate(manifest):
        out=objdir/f'used_{i}.o'
        roots_flags=[f'--undefined={name}' for name in page['entries']]
        run('arm-none-eabi-ld','-r','--gc-sections',*roots_flags,
            *(objdir/name for name in page['objects']),'-o',out)
        for line in subprocess.check_output(['arm-none-eabi-nm','-u',out],text=True).splitlines():
            field=line.split()
            if len(field)==2 and field[0]=='U':
                imports.add(field[1])
    forced=imports-linked.keys()
    print(f'{len(imports)} live imports, {len(forced)} absent from the reference',flush=True)
    rsp=build/'imports.rsp'
    def preserve(names):
        rsp.write_text(''.join(f'--undefined={name}\n' for name in sorted(names)))
    preserve(forced)
    # The experiment keeps its page adapter and heap reservation local to
    # this build. The shared page linker and loader are used unchanged.
    (project/'port/scene_pages.c').write_text(
        '#include <stdio.h>\n#include <stdlib.h>\n#include "snesds_shared.h"\n'
        '#include "snesds_code_cache.h"\n#include "snesrecomp/game/cpu.h"\n'
        'extern volatile uint32_t g_smk_frame;\n'
        'static SnesDsCodeSlot slots[] = {\n'+
        ''.join(f'    {{.overlay={{.base=(uint8_t *)(SNESDS_STOCK_HEAP_END + {i}u * SMK_SLOT_BYTES), '
                f'.capacity=SMK_SLOT_BYTES}}}},\n' for i in range(SLOT_COUNT))+
        '};\n'
        f'_Static_assert(SNESDS_STOCK_HEAP_END + {SLOT_COUNT}u * SMK_SLOT_BYTES == {heap_limit}, '
        '"invalid code slot reservation");\n'
        'static SnesDsCodeCache cache = {.slots=slots, .count=sizeof slots/sizeof slots[0]};\n'
        '/* Replay probe counters only. They do not affect page selection. */\n'
        'volatile uint32_t g_smk_scene_info[40];\n'
        f'enum {{ kPages={len(pages)}, kPageMagic=0x45504741u }};\n'
        'RecompReturn SmkSceneInvoke(CpuState *cpu, unsigned page, unsigned ordinal)\n'
        '{\n'
        '    SnesDsCodeLease lease;\n'
        '    const unsigned loaded = cache.loads;\n'
        '    g_smk_scene_info[0] = page;\n'
        '    g_smk_scene_info[1] = ordinal;\n'
        '    if (page < kPages && SnesDs_CodeAcquire(&cache, page, 0, &lease)) {\n'
        '        if (cache.loads != loaded) {\n'
        '            g_smk_scene_info[2] = cache.loads;\n'
        '            g_smk_scene_info[3] = cache.evictions;\n'
        '            if (g_smk_frame >= 3200u && g_smk_frame < 4200u) ++g_smk_scene_info[4];\n'
        '            ++g_smk_scene_info[8 + page];\n'
        '        }\n'
        '        const uint32_t *words = lease.entry;\n'
        '        const size_t bytes = lease.overlay->loaded_size;\n'
        '        if (bytes >= 12 && words[0] == kPageMagic && words[2] == (uintptr_t)words &&\n'
        '            words[1] <= (bytes-12)/4 && ordinal < words[1]) {\n'
        '            const uint32_t offset = words[3+ordinal];\n'
        '            if ((offset&1u) && (offset&~1u) >= (3+words[1])*4 && offset < bytes) {\n'
        '                RecompReturn (*entry)(CpuState *) = (void *)((uintptr_t)words + offset);\n'
        '                const RecompReturn result = entry(cpu);\n'
        '                SnesDs_CodeRelease(&lease);\n'
        '                return result;\n'
        '            }\n'
        '        }\n'
        '        SnesDs_CodeRelease(&lease);\n'
        '    }\n'
        '    ++g_smk_scene_info[5];\n'
        '    g_smk_scene_info[6] = cache.busy;\n'
        '    g_smk_scene_info[7] = cache.errors;\n'
        '    fprintf(stderr, "[SMK] scene page %u/%u unavailable\\n", page, ordinal);\n'
        '    abort();\n'
        '}\n')
    if executor_probe:
        add_bindings(project, extra)
    existing_link_flags = os.environ.get('SNESDS_LDFLAGS')
    try:
        os.environ['SNESDS_LDFLAGS'] = f'{existing_link_flags or ""} -Wl,@{rsp}'.strip()
        if trial:
            os.environ['SNESDS_LDFLAGS'] = trial_environment()['SNESDS_LDFLAGS'] + ' -Wl,--emit-relocs'
        # LTO otherwise puts each partition in one section. Relink with
        # ordinary per-function sections before changing their relative order.
        layout_stats = None
        if code_placement:
            os.environ['SNESDS_LDFLAGS'] += ' -ffunction-sections'
        elf = work/'build/game/game.elf'

        def link_resident():
            build_nds.pack(work_upstream, generated, work, jobs, replay=replay, embedded=embedded,
                           native_commands=True, packed_speed=True, thumb_size_executor=thumb_size_executor,
                           link_only=trial, scene_sizing=True, **options)
            return symbols(elf)

        for attempt in range(3):
            exported = link_resident()
            missing={name for name in imports if name not in exported or exported[name][2]=='U'}
            if not missing:
                break
            print(f'{len(missing)} more imports needed after link {attempt + 1}',flush=True)
            print(', '.join(sorted(missing)),flush=True)
            if not missing-forced or attempt==2:
                raise ValueError('Unresolved overlay imports')
            forced |= missing
            preserve(forced)
        if code_placement in ('clusters', 'affinity'):
            groups = build/'layout.json'
            excluded = build/'overlay-symbols.txt'
            excluded.write_text(''.join(n+'\n' for _, names in pages for n in names))
            graph = build/'graph.json'
            graph.write_text(json.dumps(report))
            def layout_stats_for(action, *args):
                return json.loads(subprocess.check_output([
                    'sh', shared/'tools/snesds', 'code-layout', action, '--elf', elf,
                    '--groups', groups, *args], env=core_env))
            before = layout_stats_for('install', '--shared', shared, '--report', graph,
                                      '--blocksds', core_env['BLOCKSDS'], '--exclude-file', excluded,
                                      *(['--affinity'] if code_placement == 'affinity' else []))
            exported = link_resident()

        if not trial:
            # All retained imports are now known. A smaller reservation changes
            # both the heap limit and the slot descriptors, so relink before
            # assigning executable addresses to the pages.
            slot_bytes = scene_slot_capacity(exported)
            if slot_bytes != SLOT_BYTES:
                print(f'Reducing {SLOT_COUNT} scene slots to {slot_bytes} bytes each to fit the startup heap', flush=True)
                reserve_slots(slot_bytes)
                exported = link_resident()
                stats['slot_bytes'] = SLOT_COUNT * slot_bytes
                (build/'plan.json').write_text(json.dumps(stats, indent=2)+'\n')
            memory_check = json.loads(subprocess.check_output([
                'sh', shared/'tools/snesds', 'fit', '--final-map', elf.with_suffix('.map'),
                '--elf', elf], env=core_env))
            heap = memory_check['boot_heap']
            code_origin = check_scene_heap(exported, slot_bytes, heap)
        if any(name not in exported or exported[name][2] == 'U' for name in imports):
            raise ValueError('Final resident link lost a page import')
        if code_placement in ('clusters', 'affinity'):
            layout_stats = dict(before=before, after=layout_stats_for('measure'))
            print('Static cache layout', layout_stats, flush=True)
    finally:
        if existing_link_flags is None:
            os.environ.pop('SNESDS_LDFLAGS', None)
        else:
            os.environ['SNESDS_LDFLAGS'] = existing_link_flags
    if itcm_executor and not trial:
        validate_executor_placement(exported, separate_handlers, split_tables, cold)
        if runtime_layout:
            validate_runtime_layout(exported, runtime_layout, cold)
    # LTO keeps some imported constants as local symbols. Globalize only
    # unambiguous names in a copy used as the overlay linker's symbol map.
    local_addresses = defaultdict(set)
    for line in subprocess.check_output(['arm-none-eabi-nm','-n',elf],text=True).splitlines():
        field=line.split()
        if len(field)==3 and field[2] in imports and field[1].islower():
            local_addresses[field[2]].add(int(field[0],16))
    ambiguous = [name for name, addresses in local_addresses.items() if len(addresses) != 1]
    if ambiguous:
        raise ValueError(f'Ambiguous local overlay imports: {", ".join(sorted(ambiguous))}')
    resident_symbols = elf
    if local_addresses:
        names = build / 'local-exports.txt'
        names.write_text(''.join(f'{n}\n' for n in sorted(local_addresses)))
        resident_symbols = build / 'overlay-symbols.elf'
        run('arm-none-eabi-objcopy','--globalize-symbols',names,elf,resident_symbols)

    archives=build/'images'
    if trial:
        code_origin = SCENE_END - SLOT_COUNT * slot_bytes
    origins=[arg for i in range(SLOT_COUNT) for arg in ('--origin',hex(code_origin+i*slot_bytes))]
    run('sh',shared/'tools/snesds','code-pages','link','--manifest',manifest_file,
        '--objects',objdir,'--resident-elf',resident_symbols,'--output',archives,
        '--capacity',str(slot_bytes),*origins)
    title_body_sizes = {}
    if title_sizes is None:
        for index, (group, _) in enumerate(pages):
            if group != 'title':
                continue
            page_elf = archives / f'p{index:04x}-s0.elf'
            for name, (_, size, _) in symbols(page_elf).items():
                if name.startswith(PAGE_ENTRY):
                    title_body_sizes[name.removeprefix(PAGE_ENTRY)] = size
    if trial:
        return None, None, title_body_sizes
    env=dict(os.environ,SNESDS_PACKED_IR_ASSET=str(asset),SNESDS_STOCK_RAM='1',
             SNESDS_CODE_PAGES_DIR=str(archives),SNESDS_BANNER_TITLE='SMKDS;Experimental port')
    run('sh', 'snesds/tools/make_nds.sh', GAME/'smk.sfc' if embedded else '', '',
        replay or '', cwd=work, env=env)
    if not embedded:
        files = {p.name for p in (work/'build/game/nitrofs').iterdir()}
        if files != {asset.name, 'pages.bin'}:
            raise ValueError(f'Unexpected external-ROM cartridge files: {sorted(files)}')
    (work/'build/game/snesds.nds').replace(work/'SMKDS.nds')
    cartridge = work / 'SMKDS.nds'
    metadata_path = work / 'SMKDS.build.json'
    metadata = json.loads(metadata_path.read_text())
    metadata['scene_compiler_flags'] = flags
    if code_placement:
        metadata['code_placement'] = dict(mode=code_placement, layout=layout_stats)
    memory = metadata['linked_memory']
    # The shared packed layout starts ARM7's ring at 0x0234e000. This build
    # reserves its three slots immediately below that address instead of cache 2.
    memory.update(heap_end=code_origin, heap_span_before_allocations=heap['free'],
                  boot_heap=heap, heap_after_boot_budget=heap['free']-heap['need'])
    metadata['sha256'] = sha256(cartridge.read_bytes()).hexdigest()
    image_sizes = [(archives/f'p{page:04x}-s{slot}.bin').stat().st_size
                   for page in range(len(manifest)) for slot in range(SLOT_COUNT)]
    if not image_sizes or min(image_sizes) == 0 or max(image_sizes) > slot_bytes:
        raise ValueError('Invalid linked scene image size')
    metadata['scene_pages'] = dict(stats, slots=SLOT_COUNT, slot_capacity=slot_bytes,
                                   largest_page=max(image_sizes),
                                   archive_bytes=(work/'build/game/nitrofs/pages.bin').stat().st_size)
    metadata_path.write_text(json.dumps(metadata, indent=2)+'\n')
    return cartridge, metadata_path, title_body_sizes


def validate_executor_placement(symbols, secondary_calls=False, split_tables=False, cold=()):
    start = symbols['__itcm_start'][0]
    end = symbols['__itcm_end'][0]
    if split_tables:
        dtcm = symbols['__dtcm_data_start'][0], symbols['__dtcm_data_top'][0]
        for name, (lo, hi) in [('sr_secondary_low', dtcm), ('sr_secondary_high', (start, end))]:
            address, size, _ = symbols.get(name, (0, 0, ''))
            if not size or address < lo or address + size > hi:
                raise ValueError(f'Unexpected secondary table placement for {name}')
        if symbols['sr_secondary_low'][1] != 4 * DTCM_SECONDARY_COUNT:
            raise ValueError('Unexpected secondary table split')
    secondary = r'sr_compact_wide_\d+' if secondary_calls else 'sr_compact_wide'
    for name, fast in (('sr_compact_run', 'sr_compact_run' not in cold), (secondary, False)):
        regions = {(address, size) for key, (address, size, kind) in symbols.items()
                   if re.fullmatch(name, key.split('.')[0]) and kind in 'tT' and size}
        if not regions:
            raise ValueError(f'Missing symbol for ITCM placement of {name}')
        for address, size in regions:
            contained = start <= address and address + size <= end
            overlaps = address < end and address + size > start
            if (fast and not contained) or (not fast and overlaps):
                raise ValueError(f'Unexpected ITCM placement for {name}')


def validate_runtime_layout(symbols, layout, moved=()):
    """Check the actual hot and cold routines after the final LTO link."""
    start, end = symbols['__itcm_start'][0], symbols['__itcm_end'][0]
    hot = ['sr_call_row', 'Page', 'ReadWordMiss']
    if layout != 'compact':
        hot.extend(['dispatch_cache_miss', 'sr_dsp1_project06_begin', 'sr_dsp1_project06_submit'])
    cold = ['call_row_slow', 'LoadSlot']
    if layout in ('rom-index', 'rom-rrip'):
        cold.append('VictimSlot' if layout == 'rom-rrip' else 'FlushAccessOrder')
        addr, size, _ = symbols.get('rom_index', (0, 0, ''))
        if not size or addr < symbols['__dtcm_data_start'][0] or addr + size > symbols['__dtcm_data_top'][0]:
            raise ValueError('Missing ROM cache index in DTCM')
    for name in hot + cold:
        sites = [(pc, pc + size) for key, (pc, size, kind) in symbols.items()
                 if key.split('.')[0] == name and kind in 'tT' and size]
        if not sites:
            raise ValueError(f'Missing {name} in {layout} runtime layout')
        for lo, hi in sites:
            if name in hot and name not in moved:
                valid = start <= lo and hi <= end
            else:
                valid = hi <= start or lo >= end
            if not valid:
                raise ValueError(f'Unexpected ITCM placement for {name}')


def reference_paths(directory):
    report, = directory.glob('*-regions.json')
    elf, = directory.glob('stock-*/build/game/game.elf')
    generated = report.with_name(report.name.removesuffix('-regions.json'))
    return report, elf, generated


def generate_race(upstream, output, budget, jobs, tuned_ir=False, projection_ir=False, native_hotpaths=False,
                  compact_nz=False, compact_alu=None, packed_pairs=True, packed_layout=None, packed_fast_count=0,
                  packed_secondary_calls=False, packed_secondary_split=0, direct_routes=False, native_select=False,
                  decision_graphs=0, wram_regions=None, extra_phase_limit=0, phase_liveness=False, projection_math=False, dsp1_hle=False,
                  compact_regions=False, guest_level=None, drop_unreached=False, fit=False):
    build_nds.generate(upstream, output, jobs, True, dsp1_native_commands=True,
                       packed_ir=True, native_short_runs=True, graph_race=True,
                       packed_speed=True, tuned_ir=tuned_ir, projection_ir=projection_ir,
                       native_hotpaths=native_hotpaths, race_budget=budget,
                       compact_nz=compact_nz, compact_alu=compact_alu, packed_pairs=packed_pairs,
                       packed_layout=packed_layout, packed_fast_count=packed_fast_count,
                       packed_secondary_calls=packed_secondary_calls, packed_secondary_split=packed_secondary_split,
                       direct_routes=direct_routes, native_select=native_select,
                       decision_graphs=decision_graphs, wram_regions=wram_regions,
                       extra_phase_limit=extra_phase_limit, phase_liveness=phase_liveness,
                       projection_math=projection_math, dsp1_hle=dsp1_hle, compact_regions=compact_regions,
                       guest_level=guest_level, drop_unreached=drop_unreached, fit=fit)
    run('sh',upstream/'snesrecomp-nds/tools/snesds','pack-ir',output,
        output/'packed-assets','--resident-image')


def hardware_trace_flags(existing, sample_arm9=False):
    # Reading the last guest PC forces LTO to preserve stores throughout the core.
    return (existing + ' -DSNESDS_HW_TRACE_NO_PC=1 -DSNESDS_HW_TRACE=1 -DSNESDS_HW_TRACE_BOOT_FRAME=0'
            ' -DSNESDS_HW_TRACE_SYNC=1' + (' -DSNESDS_HW_TRACE_SAMPLE=1' if sample_arm9 else '')).strip()


def resolve_scene_profile(args):
    if args.profile is None:
        args.profile = 'restored' if getattr(args, 'executor_probe', False) else 'stock'
        if args.generated:
            passes = build_nds.generation_evidence(args.generated)['requested_passes'] or {}
            if not passes.get('locality'):
                args.profile = 'restored'
            if not all(passes.get(k) for k in ('tuned_ir', 'dsp1_projection_ir', 'native_hotpaths')):
                args.profile = 'baseline'
                print('Reusing older generation with baseline compiler settings.', file=sys.stderr)
    restored = args.profile in ('restored', 'benchmark', 'stock')
    if restored or args.profile == 'compact-ir':
        args.tuned_ir = args.projection_ir = True
    defaults = dict(native_hotpaths=restored, bank_fast_bus=2 if restored else 1,
                    hirom_fast=restored, dsp_hot_arm=restored,
                    race_budget=10500 if args.profile == 'baseline' else 8000)
    # Keep the guarded stack experiment separate from the playable preset.
    if args.profile == 'stock':
        layout = 'rom-rrip' if getattr(args, 'race_lcd', 'single') == 'dual' else 'rom-index'
        defaults.update(race_budget=4000, experimental_runtime_layout=layout, video_mode='indexed')
        defaults.update(experimental_extra_phase_limit=512)
        args.experimental_phase_liveness = args.experimental_dsp1_hle = True
    else:
        defaults.update(video_mode='standard', experimental_extra_phase_limit=0)
    if args.profile == 'benchmark':
        args.experimental_dtcm_stack = True
    if args.profile in ('benchmark', 'stock'):
        args.compact_nz = args.no_packed_pairs = True
        args.experimental_itcm_executor = args.experimental_hdma_plan = True
        args.experimental_direct_routes = args.experimental_raster_spans = True
        args.experimental_native_select = True
        defaults.update(compact_alu='packed', experimental_packed_layout='both',
                        experimental_secondary_calls='tcm', experimental_code_placement='clusters',
                        experimental_wram_regions='loops', experimental_decision_graphs=48)
    else:
        defaults['experimental_decision_graphs'] = 0
    for key, value in defaults.items():
        if getattr(args, key, None) is None:
            setattr(args, key, value)


def parse_scene_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, help='default build/nds or build/nds-replay')
    parser.add_argument('--external-rom', action='store_true',
                        help='load smk.sfc from DLDI instead of embedding the ROM')
    parser.add_argument('--race-lcd', choices=('single', 'vram', 'dual', 'crop'), default='single',
                        help='stock hardware LCD layout, or vram to test ARM7 bank D alone')
    parser.add_argument('--tile0-repeat', action=argparse.BooleanOptionalAction,
                        help='fill the exterior of a non-wrapping Mode 7 field on request (stock indexed default)')
    parser.add_argument('--video-mode', choices=('standard', 'indexed', 'sparse', 'affine'),
                        help='compare shared video paths with the same core and replay')
    parser.add_argument('--upstream', type=Path, default=build_nds.default_upstream())
    parser.add_argument('--jobs', type=int, default=8)
    parser.add_argument('--replay', type=Path, help='optional dense input replay')
    parser.add_argument('--profile', choices=('stock','baseline','compact-ir','restored','benchmark'),
                        help='default stock, benchmark requires --replay')
    levels = parser.add_mutually_exclusive_group()
    levels.add_argument('--legacy-guest', action='store_true', help='retain the earlier guest profile')
    parser.add_argument('--fit', action=argparse.BooleanOptionalAction,
                        help='plan ITCM from the generated report and linked sizes (default with a guest level)')
    parser.add_argument('--drop-unreached', action=argparse.BooleanOptionalAction,
                        help='omit untraced width variants (default with a guest level)')
    for level in ('O2', 'O3'):
        levels.add_argument('-' + level, action='store_const', dest='guest_level', const=level,
                            help=f'add guest {level} to stock final generation only (unchanged ARM compiler flags)')
    parser.add_argument('--native-hotpaths', action=argparse.BooleanOptionalAction,
                        help='native specialization without forced helper inlining')
    parser.add_argument('--bank-fast-bus', type=int, choices=(1,2))
    parser.add_argument('--dsp-hot-arm', action=argparse.BooleanOptionalAction)
    parser.add_argument('--hirom-fast', action=argparse.BooleanOptionalAction)
    parser.add_argument('--dsp-word-access', action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument('--hdma-word-writes', action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument('--thumb-size-executor', action='store_true',
                        help='experiment with Thumb -Os for the resident packed executor only')
    parser.add_argument('--experimental-dtcm-stack', action='store_true',
                        help='replay only, put the top 2 KiB of the coroutine stack in DTCM')
    parser.add_argument('--compact-alu', choices=('packed', 'both'),
                        help='share ADC/SBC arithmetic in packed handlers or also in native code (experimental)')
    parser.add_argument('--experimental-itcm-executor', action='store_true',
                        help='put the primary packed handlers and small helpers in ITCM, with the rest in Thumb')
    parser.add_argument('--experimental-secondary-calls', choices=('ram', 'tcm'), nargs='?', const='ram',
                        help='call secondary handlers via a table in main RAM or split across DTCM and ITCM')
    parser.add_argument('--experimental-code-placement', choices=['sections', 'clusters', 'affinity'],
                        help='split LTO functions, cluster static edges, or also group nearby callees (affinity)')
    parser.add_argument('--experimental-wram-regions', choices=('stores', 'loops'),
                        help='allow checked stores or keep bounded loop iterations native too')
    parser.add_argument('--experimental-decision-graphs', type=int, metavar='N',
                        help='budget for branch graphs emitted as native code')
    parser.add_argument('--experimental-runtime-layout', choices=('compact', 'transfers', 'rom-index', 'rom-rrip'),
                        help='compact calls and ROM hits, with optional transfer placement and a DTCM LRU or RRIP index')
    parser.add_argument('--experimental-dsp1-hle', action='store_true',
                        help='use verified math for all DSP-1 commands, including projection')
    parser.add_argument('--experimental-projection-math', action='store_true',
                        help='use fixed-point projection math for the verified DSP-1 $06 phase')
    parser.add_argument('--experimental-phase-liveness', action='store_true',
                        help='omit overwritten stack and flag writes in proven DSP-1 phases')
    parser.add_argument('--experimental-extra-phase-limit', type=int, metavar='N',
                        help='allow proven DSP-1 phases up to N graph nodes (0..512)')
    parser.add_argument('--experimental-native-select', action='store_true',
                        help='specialize proven two-cursor decisions in shared packed code')
    parser.add_argument('--experimental-direct-routes', action='store_true',
                        help='use exact dispatch rows as compact call targets')
    parser.add_argument('--experimental-raster-spans', action='store_true',
                        help='batch unobserved scanlines and omit redundant scroll and control DMA')
    parser.add_argument('--experimental-hdma-plan', action='store_true',
                        help='reuse validated Mode 7 WRAM channel descriptors across repeated lines')
    parser.add_argument('--experimental-packed-layout', choices=('handlers', 'records', 'both'),
                        help='group neighboring handlers or reorder resident records by guest PC after graph selection')
    parser.add_argument('--no-packed-pairs', action='store_true',
                        help='experimental single-operation handlers in the final packed executor, keeping graph selection and inline dispatch')
    parser.add_argument('--compact-nz', action='store_true',
                        help='experiment with shared N/Z updates in fast memory (implies --thumb-size-executor)')
    parser.add_argument('--race-budget', type=int,
                        help='original packed-record bytes for native race blocks (minimum 5750, or 0 for benchmark)')
    parser.add_argument('--reference', type=Path, help='reuse an existing packed-speed stock build tree')
    parser.add_argument('--check-race-hle', action='store_true',
                        help='compare stock native race routines with decoded code before linking (requires CMake)')
    parser.add_argument('--generated', type=Path, help='reuse matching packed-speed generated code')
    parser.add_argument('--tuned-ir', action='store_true',
                        help='experimental IR specialization/fusion before placement')
    parser.add_argument('--projection-ir', action='store_true',
                        help='experimental DSP-1 transaction lowering before packing')
    parser.add_argument('--executor-probe', action='store_true',
                        help='two-boot packed/Thumb and VRAM test with the fixed GP replay')
    parser.add_argument('--sample-arm9', action='store_true',
                        help='enable hardware tracing with timer 3 ARM9 samples and a matching symbol map')
    parser.add_argument('--hardware-trace', action='store_true',
                        help='buffer hardware timing and append CSV on L+R+Select')
    parser.add_argument('--file-order-title', action='store_true',
                        help='retain the initial graph partition without balancing title pages')
    args = parser.parse_args(argv)
    if args.generated and (args.guest_level or args.compact_alu or args.compact_nz or args.tuned_ir or args.projection_ir or args.native_hotpaths is not None
                           or args.race_budget is not None or args.experimental_extra_phase_limit
                           or args.experimental_phase_liveness or args.experimental_projection_math or args.experimental_dsp1_hle):
        parser.error('generation settings require regeneration; omit --generated')
    resolve_scene_profile(args)
    if args.tile0_repeat is None:
        args.tile0_repeat = args.profile == 'stock' and args.video_mode == 'indexed'
    if args.race_lcd != 'single' and (args.profile != 'stock' or args.video_mode != 'indexed'
                                      or not args.tile0_repeat):
        parser.error('--race-lcd experiments require stock indexed video and tile-zero fill')
    if args.tile0_repeat and args.video_mode not in ('indexed', 'standard'):
        parser.error('tile-zero fill requires indexed or standard video')
    if args.profile == 'stock' and not args.generated and not args.legacy_guest and not args.guest_level:
        args.guest_level = 'O2'
    for switch in ('fit', 'drop_unreached'):
        if getattr(args, switch) is None:
            setattr(args, switch, bool(args.guest_level))
        if getattr(args, switch) and not args.guest_level:
            parser.error(f'--{switch.replace("_", "-")} requires -O2 or -O3')
    if args.guest_level and args.profile != 'stock':
        parser.error('-O2 and -O3 require the stock profile')
    args.game_hle = build_nds.game_hle_enabled()
    args.startup_upload = build_nds.startup_upload_mode()
    if args.startup_upload != 'manual' and (args.external_rom or args.profile != 'stock'):
        parser.error('Stock debug builds are required to change the startup upload mode')
    if not args.game_hle and (args.check_race_hle or args.external_rom or args.profile != 'stock'):
        parser.error('GAME_HLE=0 requires the stock debug build without --check-race-hle')
    if args.check_race_hle and args.profile != 'stock':
        parser.error('--check-race-hle requires the stock profile')
    if args.external_rom and (args.replay or args.hardware_trace or args.sample_arm9 or args.executor_probe):
        parser.error('--external-rom cannot include diagnostic recordings or tracing')
    if args.output is None:
        directory = 'nds-release' if args.external_rom else 'nds-replay' if args.replay else 'nds'
        args.output = GAME/'build'/directory
    if args.video_mode != 'standard' and not args.experimental_raster_spans:
        parser.error('nonstandard video modes require raster spans')
    if args.profile == 'benchmark' and not args.replay:
        parser.error('--profile benchmark requires --replay for the guarded DTCM stack')
    if args.experimental_dtcm_stack and (not args.replay or args.executor_probe):
        parser.error('--experimental-dtcm-stack requires --replay and excludes --executor-probe')
    if not 0 <= args.experimental_extra_phase_limit <= 512:
        parser.error('--experimental-extra-phase-limit must be in 0..512')
    if args.experimental_runtime_layout and not (args.experimental_itcm_executor and args.experimental_direct_routes):
        parser.error('--experimental-runtime-layout requires --experimental-itcm-executor and --experimental-direct-routes')
    if args.experimental_secondary_calls and not args.experimental_itcm_executor:
        parser.error('--experimental-secondary-calls requires --experimental-itcm-executor')
    if args.experimental_wram_regions and not args.experimental_decision_graphs:
        parser.error('--experimental-wram-regions requires --experimental-decision-graphs N')
    if args.experimental_decision_graphs < 0:
        parser.error('decision graph budget must be nonnegative')
    if args.experimental_code_placement and (args.file_order_title or args.executor_probe):
        parser.error('code placement requires the balanced scene link without the executor probe')
    if args.experimental_raster_spans and not args.experimental_hdma_plan:
        parser.error('--experimental-raster-spans requires --experimental-hdma-plan')
    if (args.experimental_itcm_executor or args.experimental_hdma_plan or args.experimental_direct_routes or
            args.experimental_native_select or args.experimental_decision_graphs) and args.executor_probe:
        parser.error('--executor-probe requires the original executor and scanout policy')
    if args.experimental_itcm_executor and args.thumb_size_executor:
        parser.error('--experimental-itcm-executor uses ARM handlers and excludes --thumb-size-executor')
    if args.experimental_packed_layout and args.executor_probe:
        parser.error('--executor-probe requires the original packed layout')
    if args.no_packed_pairs and args.executor_probe:
        parser.error('--executor-probe requires the original paired handlers')
    if args.compact_alu and args.executor_probe:
        parser.error('--executor-probe requires the original packed handlers')
    if args.compact_nz:
        if args.executor_probe:
            parser.error('--executor-probe requires the original AB1 flag implementation')
        args.thumb_size_executor = not args.experimental_itcm_executor
    # Only the untuned sizing image assumes the original selection. A
    # benchmark regenerates the final graph independently at smaller budgets.
    minimum = 0 if args.profile in ('benchmark', 'stock') else 5750
    if args.jobs < 1 or args.race_budget < minimum:
        parser.error(f'use a positive job count and a race budget of at least {minimum}')
    return parser, args


def can_reuse_reference(args):
    """The sizing build uses the original race budget and DSP firmware passes."""
    return args.race_budget == 5750 and not (
        args.guest_level or args.experimental_native_select or args.experimental_decision_graphs or
        args.experimental_direct_routes or args.experimental_itcm_executor or
        args.no_packed_pairs or args.experimental_packed_layout or args.compact_alu or
        args.compact_nz or args.tuned_ir or args.projection_ir or args.native_hotpaths or
        args.experimental_extra_phase_limit or args.experimental_phase_liveness or
        args.experimental_projection_math or args.experimental_dsp1_hle)


def main():
    parser, args = parse_scene_args()
    fast_count = ITCM_HANDLER_COUNT if args.experimental_itcm_executor else 0
    secondary_calls = args.experimental_secondary_calls is not None
    table_split = DTCM_SECONDARY_COUNT if args.experimental_secondary_calls == 'tcm' else 0
    output = prepare_output(parser, args.output)
    upstream = args.upstream.resolve()
    build_nds.require_libraries(parser, upstream)
    if args.race_lcd != 'single':
        header = upstream/'snesrecomp-nds/include/snesds_shared.h'
        if args.race_lcd != 'vram' and not header.with_name('snesds_split.h').is_file():
            parser.error('Split LCD support requires the updated platform. Set SMK_UPSTREAM="$PWD/..".')
        if 'SNESDS_ARM7_PCM_BANK_D' not in header.read_text():
            parser.error('This platform lacks bank D audio support. Use SMK_UPSTREAM="$PWD/.." with the updated libraries.')
    replay = args.replay.resolve() if args.replay else None
    if replay and not replay.is_file():
        parser.error('--replay must name a dense replay file')
    if args.executor_probe:
        from executor_probe import REPLAY_SHA256
        if not replay or build_nds.file_sha256(replay) != REPLAY_SHA256:
            parser.error('--executor-probe requires the December 10 race-finish recording')
        if args.sample_arm9 or args.hardware_trace or args.file_order_title or args.profile != 'restored':
            parser.error('--executor-probe uses the balanced restored profile without PC sampling')
        args.thumb_size_executor = True
    for name, digest in [('smk.sfc', build_nds.ROM_DIGEST), ('dsp1.bin', build_nds.FIRMWARE_DIGEST)]:
        if build_nds.file_sha256(GAME/name) != digest:
            parser.error(f'{name} does not match the verified US HiROM/DSP pair')
    output.mkdir(parents=True, exist_ok=True)

    with scratch_dir(prefix='smk-scene-pages-') as scratch_path:
        scratch = Path(scratch_path)
        dsp1_math.verify(scratch, (GAME / 'dsp1.bin').read_bytes())
        if not os.environ.get('SNESDS_TOOL'):
            cli = scratch/'snesds'
            run('go', '-C', upstream/'snesrecomp-nds', 'build', '-buildvcs=false',
                '-o', cli, './cmd/snesds')
            os.environ['SNESDS_TOOL'] = str(cli)
        reference = args.reference.resolve() if args.reference else scratch/'reference'
        if not args.reference:
            run(sys.executable,GAME/'tools/build_nds.py','--stock','--packed-ir',
                '--resident-ir','--graph-race',*([] if args.external_rom else ['--embed-rom']),
                '--upstream',upstream,
                '--output',reference,'--jobs',str(args.jobs), '--link-only',
                env=trial_environment() if args.fit else None)
        report, elf, reference_src = reference_paths(reference)
        if args.generated:
            generated_src = args.generated.resolve()
        elif can_reuse_reference(args):
            generated_src = reference_src
        else:
            generated_src = scratch/'race-generated'
            generate_race(upstream, generated_src, args.race_budget, args.jobs,
                          args.tuned_ir, args.projection_ir, args.native_hotpaths, args.compact_nz,
                          args.compact_alu, packed_pairs=not args.no_packed_pairs,
                          packed_layout=args.experimental_packed_layout, packed_fast_count=fast_count,
                          packed_secondary_calls=secondary_calls, packed_secondary_split=table_split,
                          decision_graphs=args.experimental_decision_graphs, wram_regions=args.experimental_wram_regions,
                          direct_routes=args.experimental_direct_routes, native_select=args.experimental_native_select,
                          extra_phase_limit=args.experimental_extra_phase_limit,
                          phase_liveness=args.experimental_phase_liveness,
                          projection_math=args.experimental_projection_math, dsp1_hle=args.experimental_dsp1_hle,
                          compact_regions=args.profile == 'stock', guest_level=args.guest_level,
                          drop_unreached=args.drop_unreached, fit=args.fit)
        evidence = validate_scene_generation(
            generated_src, tuned_ir=args.tuned_ir, dsp1_hle=args.experimental_dsp1_hle,
            projection_ir=args.projection_ir, native_hotpaths=args.native_hotpaths,
            packed_pairs=not args.no_packed_pairs,
            packed_layout=args.experimental_packed_layout, packed_fast_count=fast_count,
            packed_secondary_calls=secondary_calls, packed_secondary_split=table_split,
            decision_graphs=args.experimental_decision_graphs, wram_regions=args.experimental_wram_regions,
            direct_routes=args.experimental_direct_routes, native_select=args.experimental_native_select,
            region_flags=build_nds.REGION_FLAGS if args.profile == 'stock' else None,
            guest_level=args.guest_level, startup_upload=args.startup_upload)
        if args.compact_nz or args.compact_alu:
            if args.profile == 'stock':
                if (evidence['requested_passes'] or {}).get('game_hle', True) is not args.game_hle:
                    raise ValueError('Game hook policy changed. Regenerate the stock tree.')
                check_race_hle(evidence['race_hle'], GAME/'recomp/nds-race.hle',
                               generated_src/'dispatch_v2.c', enabled=args.game_hle)
                if args.check_race_hle:
                    host = scratch/'check-hle'
                    run('cmake', '-S', GAME/'tests/hle', '-B', host,
                        f'-DGENERATED={generated_src}', f'-DRUNTIME={upstream}/snesrecomp-go/runtime')
                    run('cmake', '--build', host, '--parallel', str(args.jobs))
                    records, = (generated_src/'packed-assets').glob('ir-*.bin')
                    run(host/'check_hle', GAME/'smk.sfc', GAME/'dsp1.bin', records)
            if args.compact_nz and not evidence['compact_nz_calls']:
                raise ValueError('Requested shared N/Z helpers were missing from the generated core')
            if args.compact_alu and not evidence['packed_alu_calls']:
                raise ValueError('Requested packed arithmetic helpers were missing from the generated core')
            if args.compact_alu and bool(evidence['native_alu_calls']) != (args.compact_alu == 'both'):
                raise ValueError('Native arithmetic helper use disagrees with --compact-alu')
        current_graph = generated_src/'region-report.json'
        graph_path = current_graph if current_graph.is_file() else report
        graph = json.loads(graph_path.read_bytes())
        policy = dict(embedded=not args.external_rom, dtcm_stack=args.experimental_dtcm_stack,
                      bank_fast_bus=args.bank_fast_bus, dsp_hot_arm=args.dsp_hot_arm,
                      thumb_size_executor=args.thumb_size_executor,
                      hirom_fast=args.hirom_fast, dsp_word_access=args.dsp_word_access,
                      hdma_word_writes=args.hdma_word_writes, itcm_executor=args.experimental_itcm_executor,
                      hdma_plan=args.experimental_hdma_plan, raster_spans=args.experimental_raster_spans,
                      runtime_layout=args.experimental_runtime_layout, video_mode=args.video_mode,
                      tile0_repeat=args.tile0_repeat, race_lcd=args.race_lcd)
        if args.hardware_trace or args.sample_arm9:
            # Instrument only the final scene builds. Keep reference sizing unchanged.
            os.environ['SNESDS_CFLAGS'] = hardware_trace_flags(os.environ.get('SNESDS_CFLAGS', ''), args.sample_arm9)
        cartridge, metadata, title_sizes = build_pages(
            scratch/'scene', upstream, generated_src, elf, graph, replay, args.jobs, trial=args.fit, **policy)
        if args.fit:
            policy['fit_header'] = scratch/'fit.h'
            fit = plan_itcm(upstream, generated_src, scratch/'scene', policy['fit_header'])
        if args.fit or (title_sizes and not args.file_order_title):
            if args.executor_probe:
                os.environ['SNESDS_CFLAGS'] = hardware_trace_flags(os.environ.get('SNESDS_CFLAGS', ''), False)
            # Use the actual linked Thumb sizes to fit the title into the
            # shared cache slots. No replay information drives this pass.
            cartridge, metadata, _ = build_pages(
                scratch/'balanced', upstream, generated_src, elf, graph, replay,
                args.jobs, title_sizes if title_sizes and not args.file_order_title else None,
                executor_probe=args.executor_probe,
                code_placement=args.experimental_code_placement, **policy)
        result = json.loads(metadata.read_text())
        if args.fit:
            result['fit'] = fit
            if 'SNESDS_COLD_sr_compact_run' in policy['fit_header'].read_text():
                result['effective_policy']['packed_executor'] = 'ARM -O2 main RAM, Thumb -Os secondary'
        if args.executor_probe:
            if not title_sizes:
                raise ValueError('No balanced scene pass for executor probe')
            result['executor_probe'] = dict(version=1, replay_sha256=REPLAY_SHA256,
                                            overlay_pages=3, window=[3200, 4200])
        # Keep a local map for testing the exact player. It is never packaged.
        image = cartridge.parent / 'build/game/game.elf'
        table = subprocess.check_output(['arm-none-eabi-nm', '-n', '-S', image], text=True)
        result['course_dispatch'] = check_course_dispatch(
            (GAME/'smk.sfc').read_bytes(), cartridge.read_bytes(), table)
        if not args.game_hle:
            check_no_game_hooks(GAME/'recomp/nds-race.hle', generated_src, table)
            if result['features']['sound_delay']:
                raise ValueError('Unexpected sound delay hook in compiler-only build')
        names = cartridge.with_suffix('.arm9.nm')
        names.write_text(table)
        result['arm9_symbols'] = dict(sha256=build_nds.file_sha256(names), file=names.name)
        if args.sample_arm9:
            result['arm9_samples'] = dict(symbols_sha256=build_nds.file_sha256(names),
                                          symbols=names.name, timer=3, target_hz=251)
        shutil.copyfile(names, output / names.name)
        if not args.external_rom:
            # Bind host-side port observations to the exact ARM7 program.
            # No guest instrumentation or extra cartridge is required.
            apu = cartridge.parent / 'build/arm7-stock/arm7.elf'
            names7 = cartridge.with_suffix('.arm7.nm')
            names7.write_bytes(subprocess.check_output(['arm-none-eabi-nm', '-n', '-S', apu]))
            result['arm7_symbols'] = dict(sha256=build_nds.file_sha256(names7), file=names7.name)
            shutil.copyfile(names7, output / names7.name)
        result['scene_profile'] = {
            'dtcm_stack_probe': args.experimental_dtcm_stack,
            'packed_pairs': not args.no_packed_pairs,
            'packed_layout': args.experimental_packed_layout, 'packed_fast_count': fast_count,
            'packed_secondary_calls': secondary_calls, 'packed_secondary_split': table_split,
            'code_placement': args.experimental_code_placement,
            'native_select': args.experimental_native_select,
            'decision_graphs': args.experimental_decision_graphs,
            'wram_regions': args.experimental_wram_regions,
            'direct_routes': args.experimental_direct_routes, 'raster_spans': args.experimental_raster_spans,
            'itcm_executor': args.experimental_itcm_executor, 'hdma_plan': args.experimental_hdma_plan,
            **({'runtime_layout': args.experimental_runtime_layout} if args.experimental_runtime_layout else {}),
            **({'dsp1_hle': True} if args.experimental_dsp1_hle else {}),
            'preset': args.profile, 'reused_generation': bool(args.generated),
            'fit': args.fit, 'drop_unreached': args.drop_unreached,
            **({'guest_level': args.guest_level} if args.guest_level else {}),
            'race_budget': None if args.generated else args.race_budget,
            'graph_source': 'generation' if current_graph.is_file() else 'reference',
            'graph_sha256': build_nds.file_sha256(graph_path),
            'reference_elf_sha256': build_nds.file_sha256(elf),
            'balanced': bool(title_sizes and not args.file_order_title),
        }
        metadata.write_text(json.dumps(result, indent=2)+'\n')
        for artifact in (cartridge, metadata):
            shutil.copyfile(artifact, output/artifact.name)
    print(output/'SMKDS.nds')


if __name__=='__main__':
    main()
