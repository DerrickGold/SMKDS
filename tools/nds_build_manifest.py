"""Effective build policy and source identity for native, packed and paged builds."""
from hashlib import sha256
from pathlib import Path
import json
import re
import struct


def check_course_dispatch(rom, cartridge, symbols):
    """Check the indirect course callbacks against the final ARM9 dispatch table."""
    # US HiROM, bank $80. $C309 walks the distance ladder at $DD35 down
    # to zero. Each slot points to a sprite record whose first word is
    # the actual destination of JMP ($0000,X) at $C322.
    def word(offset):
        return struct.unpack_from('<H', rom, offset)[0]

    targets = set()
    descriptors = (0xe0bc, 0xe0d8, 0xe2c3, 0xe3bc, 0xe3d8, 0xe582, 0xe63c, 0xe716, 0xed2b)
    if len(rom) < 0x50000 or any(word(0xdd35 + 2*i) == 0 for i in range(10)) or word(0xdd49):
        raise ValueError('Unexpected course distance ladder')
    for base in descriptors:
        if word(base) != 0xc309 or word(base+2) != 0xdd35:
            raise ValueError(f'Unexpected course sprite descriptor at $80:{base:04X}')
        for i in range(11):
            targets.add(word(word(base + 4 + 2*i)))
    # $E2AB uses absolute X to call one of six object states.
    for i in range(6):
        targets.add(word(0xe1b5 + 2*i))

    targets = {0x800000 | pc for pc in targets}

    # Bank $84 sound selectors have two groups separated by a null slot.
    # Both groups can be reached, e.g. from the object handler at $80:E21F.
    for base in (0xd746, 0xd786, 0xd7c6, 0xd806, 0xd885, 0xd8f9):
        for slot in (1, 2, 3, 5, 6, 7):
            targets.add(0x840000 | word(0x40000 + base + 2*slot))

    # The DS dense DispatchEntry is a PC followed by four 32-bit pointers.
    # These sites run with 16-bit accumulator and indexes (variant zero).
    match = re.search(r'^([\da-fA-F]+)\s+([\da-fA-F]+)\s+\w\s+g_dispatch_table$', symbols, re.M)
    if not match or len(cartridge) < 0x30:
        raise ValueError('Missing ARM9 course dispatch table')
    address, size = (int(group, 16) for group in match.groups())
    offset, _, load, length = struct.unpack_from('<4I', cartridge, 0x20)
    start = offset + address - load
    entry = struct.Struct('<5I')
    if (address < load or start + size > offset + length or offset + length > len(cartridge)
            or not size or size % entry.size):
        raise ValueError('Invalid ARM9 course dispatch table bounds')
    live = {pc for pc, m0x0, *_ in entry.iter_unpack(cartridge[start:start+size]) if m0x0}
    missing = sorted(targets - live)
    if missing:
        raise ValueError('Missing M0X0 course callbacks: ' + ', '.join(f'${pc >> 16:02X}:{pc & 0xffff:04X}' for pc in missing))
    return dict(sprite_slots=len(descriptors)*11, object_states=6, sound_slots=36, unique_targets=len(targets))


def startup_upload_kind(source):
    """Check emitted offers at the game's reset loop, independently of registration."""
    # This US image reads [D+$10],Y. The JSR at $F522 pushes $F524
    # and the reader wraps at $8000. Verify every specialized owner.
    # These are checks on the output, never hints to the compiler.
    streams = re.findall(r'\bcpu_offer_ipl_stream(?:_limit)?\(cpu,[^)]*\)', source)
    if streams:
        expected = "cpu_offer_ipl_stream_limit(cpu, 0x81f526u, 0x2140u, 0x10u, 0xf524u, 0x8000u)"
        return "compared" if all(x == expected for x in streams) else "other"
    if "cpu_offer_apu_upload(cpu, 0x81f526u, 0x2140u)" in source:
        return "ordinary"
    return None


def check_startup_upload(mode, offer, recorded):
    """Both the compiler request and the emitted reset loop must match the selected policy."""
    # Old builds always installed StartupUpload, even in race-hook-free builds.
    expected = 'compared' if mode == 'auto' else 'ordinary'
    if recorded.get('startup_upload_mode', 'manual') != mode or offer != expected:
        raise ValueError(f'Expected startup_upload mode {mode} and offer {expected}, '
                         f'found {recorded.get("startup_upload_mode", "manual")} and {offer}. Regenerate the tree.')


def source_identity(root):
    """Hash source content, including uncommitted edits; exclude build products."""
    root = Path(root)
    digest = sha256()
    count = 0
    for path in sorted(root.rglob('*')):
        if not path.is_file() or path.is_symlink():
            continue
        relative = path.relative_to(root)
        if any(part in ('build', '__pycache__', '.git', '.claude') for part in relative.parts):
            continue
        if path.suffix not in ('.c', '.cpp', '.h', '.inc', '.go', '.py', '.sh', '.mk', '.txt'):
            continue
        digest.update(str(relative).encode()+b'\0'+sha256(path.read_bytes()).digest())
        count += 1
    return {'sha256': digest.hexdigest(), 'files': count}


def race_hle_banks(config):
    """Bank 80 retains the original filename and four-digit manifest keys."""
    yield '80', config
    for path in sorted(config.parent.glob(config.stem + '-*' + config.suffix)):
        bank = path.stem[len(config.stem)+1:]
        if not re.fullmatch(r'[0-9A-F]{2}', bank) or bank == '80':
            raise ValueError(f'Invalid race HLE bank filename: {path}')
        yield bank, path


def race_hle_key(bank, pc):
    return pc if bank == '80' else bank + pc


def race_hle_entries(source):
    """Find actual wide, guarded entry calls, including both projection sites."""
    wrappers = re.compile(
        r'^RecompReturn bank_([0-9A-F]{2})_([0-9A-F]{4})_M0X0\(CpuState \*cpu\) \{\n'
        r'(.*?)^\}', re.M | re.S)
    call = re.compile(
        r'if \((Smk\w+)Ready\(cpu, _compiled_entry\)\) \{\s*'
        r'RecompReturn _r = \1\(cpu, _compiled_entry\);')
    return {race_hle_key(bank, pc): found[1] for bank, pc, body in wrappers.findall(source)
            if (found := call.search(body))}


def check_race_hle(entries, config, dispatch=None, *, enabled=True):
    expected = {}
    roots = set()
    resumes = set()
    for bank, path in race_hle_banks(config):
        for line in path.read_text().splitlines():
            fields = line.split('#', 1)[0].split()
            if not fields:
                continue
            if bank == '80' and fields == ['func', 'bank_80_A2C4', 'A2C4', 'entry_mx:0,0'] and not resumes:
                resumes.add('A2C4')
                continue
            if (bank == '80' and len(fields) == 3 and fields[0] == 'func' and fields[1] == 'bank_80_' + fields[2]
                    and re.fullmatch('[0-9A-F]{4}', fields[2]) and fields[2] not in roots):
                roots.add(fields[2])
                continue
            if (len(fields) != 5 or fields[0] != 'hle_func_if' or
                    not re.fullmatch(r'[0-9A-F]{4}', fields[1]) or race_hle_key(bank, fields[1]) in expected or
                    fields[3] != fields[2] + 'Ready' or fields[4] != 'source'):
                raise ValueError(f'Invalid race HLE declaration in {path}: {line}')
            expected[race_hle_key(bank, fields[1])] = fields[2]
    if roots - expected.keys():
        raise ValueError("Each race HLE restart entry must have a conditional wrapper")
    if resumes != ({'A2C4'} if expected.get('A2A3') == 'SmkGrid' else set()):
        raise ValueError('The opponent loop needs its 16-bit A2C4 continuation')
    if dispatch is not None or resumes:
        table = dispatch.read_text() if dispatch is not None else ''
        for pc in roots | resumes:
            if not re.search(r'\{\s*0x80' + pc + r'u,\s*\{\s*bank_80_' + pc + r'_M0X0,', table):
                raise ValueError(f'Missing 16-bit dispatch entry for {pc}. Regenerate the stock tree.')
    if not expected or entries != (expected if enabled else {}):
        raise ValueError('Stock race HLE wrappers differ from nds-race.hle. Regenerate the stock tree.')


def check_no_game_hooks(config, generated, symbols):
    """Guard all widths, public predicates and the separate weak IRQ path."""
    forbidden = {'SmkRasterInterrupt'}
    configs = [path for _, path in race_hle_banks(config)]
    configs.extend(config.parent.glob('bank*.cfg'))
    for path in configs:
        for line in path.read_text().splitlines():
            fields = line.split('#', 1)[0].split()
            if fields and fields[0] == 'hle_func_if':
                forbidden.update(fields[2:4])
    names = re.compile(r'\b(?:' + '|'.join(re.escape(x) for x in sorted(forbidden)) + r')\b')
    for path in generated.iterdir():
        if path.suffix not in {'.c', '.h', '.inc'} or not path.is_file():
            continue
        match = names.search(path.read_text())
        if match:
            raise ValueError(f'Unexpected game hook {match.group()} in {path.name}')
    for line in symbols.splitlines():
        fields = line.split()
        # nm may retain a weak undefined reference to the optional IRQ.
        if len(fields) >= 3 and fields[-2] not in ('w', 'v', 'U') and names.match(fields[-1]):
            raise ValueError(f'Unexpected linked game hook {fields[-1]}')


def script_emission(generated, source):
    """Count emitted C sites, never dynamic calls or linked bytes."""
    header = generated / 'script_calls.h'
    if not header.is_file():
        return None
    report = generated / 'script_calls.json'
    discovery = json.loads(report.read_text()) if report.is_file() else {}
    # Count literal-PC direct calls only. Shared helper declarations and
    # arbitrary host invocations of sr_try_script_call are not guest sites.
    calls = re.findall(r'\bsr_compact_script_call_[0-9a-f]+\(\s*cpu,\s*_entry_s,\s*0x([0-9a-f]{6})u\)', source, re.I)
    return {
        'header_bytes': header.stat().st_size,
        'selected_sites': discovery.get('selected_sites'),
        'direct_call_expressions': len(calls),
        'distinct_direct_pcs': sorted({pc.upper() for pc in calls}),
        'threaded_hook_returns': source.count('return cpu_finish_hle_threaded_return('),
        'ordinary_hook_returns': source.count('return cpu_finish_hle_return('),
    }


def generation_evidence(generated):
    generated = Path(generated)
    provenance = generated/'ir-optimizations.json'
    joined = '\n'.join(path.read_text() for path in generated.glob('*.c'))
    joined = re.sub(r'^extern[^\n]*sr_dsp1_project06_[^\n]*$', '', joined, flags=re.M)
    header_file = generated/'compact_v2.h'
    header = header_file.read_text() if header_file.is_file() else ''
    modes = re.findall(r'^#define SNESRECOMP_COMPACT_WRAM_REGIONS_(\w+) 1$', header, re.M)
    if len(modes) > 1 or modes and modes[0] not in ('STORES', 'LOOPS'):
        raise ValueError('Invalid wram_regions evidence')
    graphs = re.search(r'^#define SNESRECOMP_COMPACT_DECISION_GRAPHS (\d+)$', header, re.M)
    table_split = re.search(r'^#define SNESRECOMP_COMPACT_SECONDARY_SPLIT (\d+)$', header, re.M)
    fast_count = re.search(r'^#define SNESRECOMP_COMPACT_FAST_COUNT (\d+)$', header, re.M)
    alu = re.compile(r'\bsr_packed_(?:add|sub)(?:8|16)\(cpu,')
    hle = re.search(r'^#define SNESRECOMP_DSP1_COMMAND_HLE (\d+)$', joined, re.M)
    support = generated/'compact_v2.c'
    packed_calls = len(alu.findall(support.read_text())) if support.is_file() else 0
    offer = startup_upload_kind(joined)
    return {
        'requested_passes': json.loads(provenance.read_text()) if provenance.is_file() else None,
        'script_emission': script_emission(generated, joined),
        'provenance_status': 'recorded' if provenance.is_file() else 'unknown_reused_tree',
        'projection_transaction_sites': len(re.findall(r'\bsr_dsp1_project06_begin\s*\(',joined)),
        'projection_read_sites': len(re.findall(r'\bsr_dsp1_project06_read\s*\(',joined)),
        'startup_upload': offer is not None,
        'startup_upload_offer': offer,
        'packed_alu_calls': packed_calls,
        'native_alu_calls': len(alu.findall(joined)) - packed_calls,
        'compact_nz_calls': len(re.findall(r'\bsr_compact_(?:a_)?nz(?:8|16)\(cpu,', joined)),
        'race_hle': race_hle_entries(joined),
        'dsp1_hle': bool(hle),
        'native_dsp_phases': int(hle[1]) if hle else joined.count('static void NativePhase'),
        'inlined_helpers': header.count('static inline __attribute__((always_inline)) void sr_compact_'),
        'shipping': '#define SNESRECOMP_COMPACT_SHIPPING_OUTPUT 1' in header,
        'resident_image': '#define SNESDS_PACKED_IR_IS_RESIDENT 1' in header,
        'packed_fast_count': int(fast_count[1]) if fast_count else 0,
        'wram_regions': modes[0].lower() if modes else None,
        'decision_graphs': int(graphs[1]) if graphs else 0,
        'packed_secondary_split': int(table_split[1]) if table_split else 0,
        'native_select': '#define SNESRECOMP_COMPACT_NATIVE_SELECT 1' in header,
        'direct_routes': '#define SNESRECOMP_COMPACT_DIRECT_ROUTES 1' in header,
        'packed_secondary_calls': '#define SNESRECOMP_COMPACT_SECONDARY_CALLS 1' in header,
        'packed_pairs': '#define SNESRECOMP_COMPACT_PACKED_PAIRS 1' in header,
        'handler_layout': '#define SNESRECOMP_COMPACT_HANDLER_LAYOUT 1' in header,
        'record_layout': '#define SNESRECOMP_COMPACT_RECORD_LAYOUT 1' in header,
        'inline_packed_dispatch': '#define SNESRECOMP_COMPACT_INLINE_PACKED_DISPATCH 1' in header,
        'native_short_runs': '#define SNESRECOMP_COMPACT_NATIVE_SHORT_RUNS 1' in header,
    }


def effective_policy(env, packed, resident_ir, hybrid_ir, itcm):
    hot = int(env['SMK_HOT_ARM'])
    bank_bus = int(env['SMK_BANK_FAST_BUS']) if int(env['SMK_FAST_BUS']) else 0
    unit = 'ARM -O2' if hot==2 else ('Thumb -Oz LTO' if packed else 'Thumb -Os')
    return {
        'generated_banks': {'compiler':unit,'fast_bus':bank_bus},
        'shared_operations': {'compiler':('ARM' if hot==2 else 'Thumb')+' -O2',
                              'fast_bus':int(env['SMK_FAST_BUS'])},
        'packed_executor': ('ARM -O2 ITCM, Thumb -Os secondary'
                            if '-DSNESDS_ITCM_EXECUTOR=1' in env.get('SNESDS_RUNTIME_DEFS', '').split()
                            else 'Thumb -Os' if env.get('SMK_THUMB_SIZE_EXECUTOR') == '1'
                            else 'ARM -O2' if resident_ir or hybrid_ir else unit if packed else None),
        'hot_c_runtime': 'ARM -O2'+(' LTO' if packed else '') if hot else unit,
        'dsp_program': 'ARM -O2'+(' LTO' if packed else '') if hot else unit,
        'dsp_cpp_runtime': 'ARM -O2'+(' LTO' if packed else '') if hot==2 or env['SMK_DSP_HOT_ARM']=='1' else unit,
        'known_hirom_mapping': env['SMK_HIROM_FAST']=='1' and int(env['SMK_FAST_BUS'])==2,
        'rom_storage': 'resident' if env['SNESDS_ROM_PAGING']=='0' else 'paged',
        'dsp_word_access':env['SMK_DSP_WORD_ACCESS']=='1',
        'hdma_word_writes':env['SMK_HDMA_WORD_WRITES']=='1',
        'itcm_mechanism': ('source_attributes' if packed else 'symbol_lists') if itcm else 'off',
        'fast_resident': '-DSNESDS_FAST_RESIDENT=1' in env.get('SNESDS_RUNTIME_DEFS', '').split(),
        'lto': bool(packed),
    }


def itcm_report(nm_lines, env, itcm_bytes):
    requested = []
    missing = []
    names = {line.split()[-1] for line in nm_lines if line.strip()}
    for filename in env.get('SNESDS_ITCM_LIST','').split(','):
        if not filename:
            continue
        for line in Path(filename).read_text().splitlines():
            item = line.split('#')[0].strip()
            if item:
                requested.append(item)
                if item.lstrip('?').split('@')[0] not in names:
                    missing.append(item)
    # Use the linked alias, not an assumed CPU ITCM address. Identify placement in either
    # the object-rewrite or source-attribute path (including linker veneers).
    addresses = {parts[-1]:int(parts[0],16) for line in nm_lines if len(parts:=line.split())==3}
    start = addresses.get('__itcm_start',0)
    placed = []
    for line in nm_lines:
        fields = line.split()
        if len(fields)==3 and fields[1] in 'tTW' and start <= (int(fields[0],16) & ~1) < start+itcm_bytes:
            placed.append(fields[2])
    return {'start':start,'bytes':itcm_bytes,'placed_symbols':sorted(set(placed)),
            'requested_symbols':requested,'absent_requested_symbols':missing}

def check_guest_level(generated, recorded, guest_level):
    """The port records the requested level. The compiler records the resolved passes."""
    if recorded.get('guest_level') != guest_level:
        raise ValueError('Unexpected guest optimization level in ir-optimizations.json. Regenerate the tree.')
    path = generated/'optimization-manifest.json'
    if not path.is_file():
        if guest_level:
            raise ValueError('Missing optimization-manifest.json. Regenerate the tree.')
        return  # Legacy builds need no compiler sidecar.
    manifest = json.loads(path.read_text())
    if manifest.get('level') != (guest_level or 'legacy'):
        raise ValueError('Unexpected guest optimization level in optimization-manifest.json. Regenerate the tree.')
    if not guest_level:
        return
    if manifest.get('compact_code') is not True or manifest.get('profile') != 'shipping':
        raise ValueError('Guest optimization requires compact shipping output.')
    required = {'promote-state', 'packed-runs', 'packed-flow', 'packed-families', 'direct-routes',
                'region-state', 'graph-state', 'region-memory', 'region-profit',
                'share-region-bodies', 'share-call-exits'}
    if guest_level == 'O3':
        required.update(('algorithm-loops', 'algorithm-fill'))
    enabled = {row['name'] for row in manifest.get('passes', []) if row.get('enabled') is True}
    if ('drop-unreached' in enabled) != recorded.get('drop_unreached', False):
        raise ValueError('Unexpected drop-unreached policy in optimization-manifest.json')
    if required - enabled:
        raise ValueError('Missing guest optimizations in optimization-manifest.json: ' +
                         ', '.join(sorted(required - enabled)))


def validate_scene_generation(generated, *, tuned_ir, projection_ir, native_hotpaths, packed_pairs=True,
                              packed_layout=None, packed_fast_count=0, packed_secondary_calls=False,
                              packed_secondary_split=0, direct_routes=False, native_select=False,
                              decision_graphs=0, wram_regions=None, dsp1_hle=False, region_flags=None, guest_level=None,
                              startup_upload='manual'):
    """Check the actual tree, including packed handlers, before compiling any pages."""
    evidence = generation_evidence(generated)
    recorded = evidence['requested_passes'] or {}
    check_guest_level(generated, recorded, guest_level)
    required = ['shipping', 'native_short_runs', 'inline_packed_dispatch',
                'resident_image', 'startup_upload', 'native_dsp_phases']
    if projection_ir:
        required.extend(['projection_transaction_sites', 'projection_read_sites'])
    missing = [key for key in required if not evidence[key]]
    if region_flags is not None and recorded.get('locality') != list(region_flags):
        missing.append('matching compact region passes')
    if (recorded.get('dsp1_hle', False) is not dsp1_hle or evidence['dsp1_hle'] is not dsp1_hle
            or (dsp1_hle and evidence['native_dsp_phases'] != 85)):
        missing.append('matching dsp1_hle policy')
    # Older manifests had paired handlers with no explicit pairing field.
    # Never accept a missing pair marker as evidence for the unpaired trial.
    if (evidence['packed_pairs'] != packed_pairs or
            recorded.get('packed_pairs', True) is not packed_pairs or
            (not packed_pairs and recorded.get('graph_packed_pairs') is not True)):
        missing.append('matching packed_pairs policy')
    if (recorded.get('packed_fast_count', 0) != packed_fast_count or
            evidence['packed_fast_count'] != packed_fast_count):
        missing.append('matching packed_fast_count policy')
    if (recorded.get('wram_regions') != wram_regions or evidence['wram_regions'] != wram_regions
            or (wram_regions and decision_graphs <= 0)):
        missing.append('matching wram_regions policy')
    if (recorded.get('decision_graphs', 0) != decision_graphs or
            evidence['decision_graphs'] != decision_graphs):
        missing.append('matching decision_graphs policy')
    if (recorded.get('native_select', False) is not native_select or
            evidence['native_select'] is not native_select):
        missing.append('matching native_select policy')
    if (recorded.get('direct_routes', False) is not direct_routes or
            evidence['direct_routes'] is not direct_routes):
        missing.append('matching direct_routes policy')
    if (recorded.get('packed_secondary_calls', False) is not packed_secondary_calls or
            evidence['packed_secondary_calls'] is not packed_secondary_calls):
        missing.append('matching packed_secondary_calls policy')
    if (recorded.get('packed_secondary_split', 0) != packed_secondary_split or
            evidence['packed_secondary_split'] != packed_secondary_split):
        missing.append('matching packed_secondary_split policy')
    if (recorded.get('packed_layout') != packed_layout or
            evidence['handler_layout'] != (packed_layout in ('handlers', 'both')) or
            evidence['record_layout'] != (packed_layout in ('records', 'both'))):
        missing.append('matching packed_layout policy')
    for key, enabled in [('tuned_ir', tuned_ir), ('dsp1_projection_ir', projection_ir),
                         ('native_hotpaths', native_hotpaths)]:
        if enabled and not recorded.get(key):
            missing.append(key)
    assets = list((generated/'packed-assets').glob('ir-*.bin'))
    header = (generated/'compact_v2.h').read_text()
    if len(assets) != 1 or f'nitro:/{assets[0].name}' not in header or (
            f'#define SNESDS_PACKED_IR_BYTES {assets[0].stat().st_size}u' not in header):
        missing.append('matching packed asset')
    elif assets[0].stem != 'ir-' + sha256(assets[0].read_bytes()).hexdigest()[:12]:
        missing.append('matching packed asset digest')
    if missing:
        raise ValueError('scene generation missing ' + ', '.join(missing) + '. Regenerate the tree.')
    check_startup_upload(startup_upload, evidence['startup_upload_offer'], recorded)
    return evidence


def linked_memory(link_log, addresses):
    """Report what the linker actually placed. Startup allocations come later."""
    # GNU ld prints an integral KiB/MiB count when the byte count is exact.
    scale = {'B': 1, 'KB': 1024, 'MB': 1024 * 1024}
    regions = {name: int(size) * scale[unit] for name, size, unit in re.findall(
        r'^\s*(ewram|itcm|dtcm):\s+(\d+)\s+(B|KB|MB)\b', link_log, re.M)}
    if '__end__' in addresses:
        regions['resident_end'] = addresses['__end__']
    return regions
