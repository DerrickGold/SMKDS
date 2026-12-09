"""Check a matched SMK reset upload experiment against the timed stock runner.

Run from SMKDS. The separate observer runner must support the ordered-port
patch in the coverage ledger. Only use the stock runner for measurements.
"""
import argparse
import csv
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import struct
import subprocess

import check_stock_race as race
from nds_paths import scratch_dir


def symbols(path, record):
    if sha256(path.read_bytes()).hexdigest() != record['sha256']:
        raise ValueError(f'Stale symbol map {path}')
    result = {}
    for line in path.read_text().splitlines():
        fields = line.split()
        if len(fields) >= 3 and re.fullmatch('[0-9a-fA-F]{8}', fields[0]):
            result[fields[-1]] = int(fields[0], 16)
    return result


def arm7_digest(image):
    offset, size = struct.unpack_from('<I8xI', image, 0x30)
    if offset < 512 or not size or offset + size > len(image):
        raise ValueError('Invalid ARM7 image extent')
    return sha256(image[offset:offset+size]).hexdigest()


def schedules(path):
    digest = sha256()
    counts = [0] * 4
    with path.open(newline='') as f:
        for r in csv.DictReader(f):
            p, v, t, at = (int(r[k]) for k in ('port', 'value', 'target', 'visible'))
            if not (0 <= p < 4 and 0 <= v < 256 and 0 <= t <= at):
                raise ValueError('Invalid ARM7 queue sample')
            digest.update(f'{p},{v},{t},{at}\n'.encode())
            counts[p] += 1
    if not all(counts):
        raise ValueError('Incomplete port history')
    return dict(ports=counts, ordered_sha256=digest.hexdigest())


def executed(mode, counts):
    # Entry counters alone include rejected offers. TransferPackets records
    # the next step. Ordered equivalence and timing are separate checks.
    def hits(*names):
        return sum(n for key, n in counts.items() if key.partition('.')[0] in names)
    if hits('RtlRunFrame') != 2:
        raise ValueError('Probe must stop at the second guest boundary')
    if not any(k.partition('.')[0] == 'TransferPackets' for k in counts):
        raise ValueError('Missing packet counter. A missing symbol cannot establish zero transfers.')
    manual = hits('StartupUpload')
    automatic = hits('offer_ipl_stream', 'cpu_offer_ipl_stream_limit')
    packets = hits('TransferPackets')
    if mode not in ('manual', 'auto', 'scalar') or (
            bool(manual) != (mode == 'manual') or bool(automatic) != (mode == 'auto')
            or bool(packets) != (mode != 'scalar')):
        raise ValueError(f'Unexpected {mode} execution or missing symbols: {counts}')


def build_settings(meta):
    # ELF and graph identities are recorded per arm. Their contents
    # change with codegen. Compare the options that produced them.
    options = dict(meta['scene_profile'])
    identities = {k:options.pop(k) for k in ('reference_elf_sha256', 'graph_sha256')}
    overrides = dict(meta['override_values'])
    key = 'SNESDS_LDFLAGS'
    if key in overrides:
        overrides[key] = re.sub(r'(?<!\S)-Wl,@\S+/smk-scene-pages-[^/\s]+/balanced/imports\.rsp(?=\s|$)',
                                '-Wl,@balanced/imports.rsp', overrides[key])
    return options, overrides, identities


def summarize(arms):
    if len(arms) != 3 or [a['mode'] for a in arms] != ['scalar', 'manual', 'auto']:
        raise ValueError('Expected scalar, manual and automatic results in order')
    for arm in arms:
        executed(arm['mode'], arm['entries'])
        if arm['checkpoints'] != 64 or len(arm['ordered_wram']) != 64:
            raise ValueError('Incomplete WRAM history')
        for k in ('settings', 'ordered_wram', 'queue'):
            if not arm[k] or arm[k] != arms[0][k]:
                raise ValueError(f"Mismatched {k} for {arm['mode']}")
    scalar, manual, automatic = (arm['generated'] for arm in arms)
    if not scalar or scalar != manual or not automatic or scalar == automatic:
        raise ValueError('Expected identical scalar/manual code and distinct automatic code')
    a, b, c = [arm['boot_cycles'] for arm in arms]
    if min(a, b, c) <= 0:
        raise ValueError('Missing model clock')
    return dict(scope='Reset upload only, existing race hooks retained',
                saved_cycles_manual=a-b, saved_cycles_auto=a-c,
                recovery_percent=round(100*(a-c)/(a-b), 3) if a > b else None)


def history(rows, end):
    if len(rows) <= end:
        raise ValueError(f'Increase --frames to cover guest boundary {end}')
    for i, row in enumerate(rows[:end+1]):
        if int(row['boundary']) != i or int(row['counter']) != i or not re.fullmatch(
                '[0-9a-fA-F]{16}', row['wram_fnv64']):
            raise ValueError(f'Invalid guest boundary {i}')
    return sha256('\n'.join(r['wram_fnv64'] for r in rows[1:end+1]).encode()).hexdigest()


def capture(image, meta, arm9, arm7, runner, observer, recording, frames):
    if frames <= 0 or runner == observer:
        raise ValueError('Use a positive frame count and separate timed and observer runners')
    origin = race.provenance(meta, sha256(runner.read_bytes()).hexdigest())
    mode = origin['startup_upload_mode']
    f = meta['features']
    if (origin['script_mode'] != 'auto' or origin['game_hle'] is not True or
            origin['public_race_hooks'] != 65 or not origin['sound_delay_hook'] or
            origin['manual_rear_hle'] is not False or
            origin['manual_startup_upload'] is not (mode == 'manual') or
            origin['startup_upload_offer'] != ('compared' if mode == 'auto' else 'ordinary') or
            f['ram_mib'] != 4 or f['hardware_trace'] or f['mode7_tile0_repeat'] or
            f['spc_mode'] != 'upload' or not f['rom_embedded'] or not meta['scene_profile']['balanced']):
        raise ValueError('Expected stock debug, automatic scripts and only the reset upload varied')
    if sha256(image).hexdigest() != meta['sha256']:
        raise ValueError('Stale cartridge')
    inputs = race.race_input(recording, False)
    names = {'offer_ipl_stream', 'cpu_offer_ipl_stream_limit', 'StartupUpload', 'TransferPackets',
             'RtlApuTransferIplBytes', 'cpu_offer_apu_upload', 'RtlRunFrame'}
    pcs = {k: v & ~1 for k, v in arm9.items() if k.partition('.')[0] in names}
    frame_pc = pcs['RtlRunFrame']
    push, = [a for k, a in arm7.items() if k.partition('.')[0] == 'PushPort']
    with scratch_dir(prefix='smk-boot-') as scratch:
        work = Path(scratch)
        cart = work/'SMKDS.nds'
        cart.write_bytes(race.with_replay(image, inputs))

        def run(exe, limit, trace=False):
            dst = work/('observed' if trace else 'timed')
            dst.mkdir()
            env = {k:v for k,v in os.environ.items() if k not in (
                'SNESDS_ARM7_PORTS', 'SNESDS_ARM9_PCS', 'SNESDS_ARM9_STOP_AFTER')}
            if trace:
                env.update(SNESDS_ARM7_PORTS=f"{push:#x}:{arm7['s_now']:#x}:{work}/ports.csv",
                           SNESDS_ARM9_PCS=','.join(map(hex,sorted(set(pcs.values()))))+f':{work}/hits.csv',
                           SNESDS_ARM9_STOP_AFTER=f'{frame_pc:#x}:2')
            result = subprocess.run([exe, cart, '--ram', '0', '--no-jit', '--arm9-cache', 'timed',
                '--fast', '--headless', '--frames', str(limit), '--guest-csv', dst/'guest.csv',
                '--guest-frame-pc', hex(frame_pc), '--guest-wram', hex(arm9['g_ram']),
                '--cache-counter', hex(arm9['g_smk_frame'])], cwd=dst, env=env, text=True,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, check=True)
            if ('main RAM 4 MB (mask 003FFFFF), JIT off' not in result.stdout or
                    '[arm9-cache timed]' not in result.stdout or
                    (trace and f'[ordered] STOP pc=0x{frame_pc:08x} hits=2 (inclusive)' not in result.stdout)):
                raise ValueError('Missing stock timing or observer confirmation')
            with (dst/'guest.csv').open(newline='') as stream:
                return list(csv.DictReader(stream))

        rows = run(runner, frames)
        ordered = history(rows, 64)
        check = run(observer, int(rows[64]['display_frame'])+5, True)
        if history(check, 64) != ordered or rows[:65] != check[:65]:
            raise ValueError('Observer changed modeled clocks or guest state')
        with (work/'hits.csv').open(newline='') as stream:
            hits = {int(r['pc'],16): int(r['hits']) for r in csv.DictReader(stream)}
        counts = {k:hits[v] for k,v in pcs.items()}
        queue = schedules(work/'ports.csv')
        executed(mode, counts)
        settings = {k:origin[k] for k in ('compiler_source', 'source_identity', 'scene_compiler_flags',
            'runner_sha256', 'script_mode', 'game_hle', 'public_race_hooks', 'manual_rear_hle',
            'sound_delay_hook', 'dsp1_device_hle', 'ram_mib', 'jit', 'cache')}
        options, overrides, identities = build_settings(meta)
        settings.update(policy=origin['target_policy'], options=options,
                        overrides=overrides, observer=sha256(observer.read_bytes()).hexdigest(),
                        recording=sha256(inputs).hexdigest(), arm7=arm7_digest(image),
                        arm7_symbols=meta['arm7_symbols']['sha256'],
                        hooks=meta['generation']['race_hle'], backend=f['spc_mode'])
        return dict(mode=mode, settings=settings, artifacts=identities, cartridge=meta['sha256'],
                    generated=origin['generated_sha256'], memory=origin['linked_memory'],
                    queue=queue, entries=counts, ordered_wram=ordered, checkpoints=64,
                    boot_cycles=int(rows[1]['model_cycles'])-int(rows[0]['model_cycles']),
                    boot=race.measure(rows,0,1), after_boot=race.measure(rows,1,64))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--compare', nargs=3, type=Path, metavar=('A','B','C'))
    parser.add_argument('--recording', type=Path)
    parser.add_argument('--runner', type=Path, default=race.ROOT.parent/'melonDS-bigram/build-core/melonds-stock')
    parser.add_argument('--observer', type=Path)
    parser.add_argument('--frames', type=int, default=4800)
    args = parser.parse_args()
    if args.compare:
        result = summarize([json.loads(path.read_text()) for path in args.compare])
    else:
        if Path.cwd() != race.ROOT or not args.observer or not args.recording:
            parser.error('Run from the game directory with --observer and --recording')
        nds = race.ROOT/'build/debug/SMKDS.nds'
        meta = json.loads(nds.with_suffix('.build.json').read_text())
        maps = [symbols(nds.with_suffix(f'.{name}.nm'),meta[name+'_symbols']) for name in ('arm9','arm7')]
        result = capture(nds.read_bytes(), meta, *maps, args.runner.resolve(),
                         args.observer.resolve(), args.recording, args.frames)
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    main()
