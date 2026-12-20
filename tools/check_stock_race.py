"""Validate and time the local Grand Prix finish recording with stock melonDS."""
import argparse
import csv
from hashlib import sha256
import json
from pathlib import Path
import re
import statistics
import struct
import subprocess
from nds_paths import scratch_dir

ROOT = Path(__file__).resolve().parents[1]
# Same dense recording and ordered boundary hashes as the retained callback run.
# These are validation checks only. Neither is an input to code generation.
REPLAY = 'ac6df7edcb7d4a63afbe2471eba3d32c16f56f1374cf971ed5fa8de3d1be611b'
WRAM = 'b0efb5ab46c25e2fed2b9bb09f705bcea70a8cbe14820bbce48d169a1092f690'
# One X press during the first race, with all steering inputs left intact.
# Captured once from the standard map/driver dispatch before rear-view HLE.
REAR_WRAM = 'b2bf4c276ba67a5006168193abd591280eee99c2094f4b1667777369fbbb0ace'
ARM9_HZ = 2 * 33_513_982
DISPLAY_HZ = 33_513_982 / 560_190
LAST = 9296


def measure(rows, lo, hi):
    first, last = rows[lo], rows[hi]
    n = hi - lo
    elapsed = sorted((int(b['arm9_timestamp']) - int(a['arm9_timestamp'])) * 1000 / ARM9_HZ
                     for a, b in zip(rows[lo:hi], rows[lo+1:hi+1]))
    refreshes = int(last['display_frame']) - int(first['display_frame'])
    if min(elapsed) <= 0 or refreshes <= 0:
        raise ValueError('Invalid guest or display clock')
    result = dict(start=lo, end=hi, frames=n, guest_fps=round(n * DISPLAY_HZ / refreshes, 4),
                  extra_refreshes=refreshes - n,
                  mean_ms=round(statistics.mean(elapsed), 5),
                  median_ms=round(statistics.median(elapsed), 5),
                  p95_ms=round(elapsed[(95*n-1)//100], 5),
                  misses_per_frame={key: round((int(last[key])-int(first[key]))/n, 3)
                                    for key in ('i_miss', 'read_miss', 'write_miss')})
    # Timestamps include time waiting for the display. The timed interpreter
    # also reports cumulative modeled cycles on newer runners.
    if 'model_cycles' in first:
        work = sorted((int(b['model_cycles']) - int(a['model_cycles'])) * 1000 / ARM9_HZ
                      for a, b in zip(rows[lo:hi], rows[lo+1:hi+1]))
        if min(work) < 0:
            raise ValueError('Non-monotonic ARM9 model clock')
        result.update(model_mean_ms=round(statistics.mean(work), 6),
                      model_p95_ms=round(work[(95*n-1)//100], 6))
    return result


def race_input(path, rear):
    data = bytearray(path.read_bytes())
    if sha256(data).hexdigest() != REPLAY:
        raise ValueError('Expected the original Grand Prix finish recording')
    if rear:
        for frame in range(1570, 1576):
            index, keys = struct.unpack_from('<II', data, frame * 8)
            if index != frame or keys & 0x200:
                raise ValueError('Expected a dense recording with X released')
            struct.pack_into('<I', data, frame * 8 + 4, keys | 0x200)
    return data


def _crc16(data):
    crc = 0xffff
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ (0xa001 if crc & 1 else 0)
    return crc


def with_replay(cartridge, recording):
    """Append the input file to a scratch copy of a standard debug image.

    The scene linker aligns the NitroFS tables to sectors. Use the padding
    for one more entry so the code, pages and existing files never move.
    Refuse other layouts, including cartridges already carrying a replay.
    """
    img = bytearray(cartridge)
    if len(img) < 512 or _crc16(img[:0x15e]) != int.from_bytes(img[0x15e:0x160], 'little'):
        raise ValueError('Invalid NDS header')
    fnt, names, fat, files = struct.unpack_from('<4I', img, 64)
    name = b'\x0areplay.rec'
    marker = b'NitroFS!'
    end = fat + files
    if (not 512 <= fnt < fnt + names + len(name) <= fat < end + 16 <= len(img)
            or files != 24 or img[end:end+8] != marker
            or not re.fullmatch(rb'\x08\0{5}\x01\0\x13ir-[0-9a-f]{12}\.bin\x09pages\.bin\x07rom\.sfc\0',
                                img[fnt:fnt+names])
            or any(img[fnt+names:fnt+names+len(name)]) or any(img[end+8:end+16])):
        raise ValueError('Expected the three-file NitroFS layout of make debug')
    img[fnt+names-1:fnt+names+len(name)] = name + b'\0'
    img[end:end+16] = struct.pack('<II', len(img), len(img)+len(recording)) + marker
    struct.pack_into('<I', img, 68, names+len(name))
    struct.pack_into('<I', img, 76, files+8)
    img += recording
    struct.pack_into('<I', img, 128, len(img))
    struct.pack_into('<H', img, 0x15e, _crc16(img[:0x15e]))
    img += bytes(-len(img) % 512)
    if len(img) > (128 * 1024 << img[20]):
        raise ValueError('Recording exceeds the cartridge capacity')
    return img


def verify(path, rear=False):
    with path.open(newline='') as stream:
        rows = list(csv.DictReader(stream))[:LAST+1]
    if len(rows) != LAST+1:
        raise ValueError(f'Replay stopped before guest boundary {LAST}')
    for i, row in enumerate(rows):
        if int(row['boundary']) != i or int(row['counter']) != i:
            raise ValueError(f'Guest boundary {i} missing or repeated')
        if len(row.get('wram_fnv64') or '') != 16:
            raise ValueError(f'Invalid WRAM sample at guest boundary {i}')
    digest = sha256('\n'.join(row['wram_fnv64'] for row in rows[1:]).encode()).hexdigest()
    if digest != (REAR_WRAM if rear else WRAM):
        raise ValueError(f'WRAM history differs from the reference ({digest})')
    return dict(wram_sha256=digest, race=measure(rows, 1500, 7308),
                after_switch=measure(rows, 1650, 7308), initial=measure(rows, 1650, 2600),
                busy_section=measure(rows, 3200, 4200), finish=measure(rows, 7308, LAST))


def provenance(meta, runner_hash):
    """Keep the code generator, target compiler and emulator identifiable separately."""
    gen = meta.get('generation') or {}
    features = meta.get('features', {})
    repeat = features.get('mode7_tile0_repeat')
    if 'mode7_tile0_repeat' in features:
        compiled = '-DSNESDS_VIDEO_M7_TILE0=1' in features.get('video_flags', [])
        if repeat is not compiled:
            raise ValueError('Mode 7 tile-zero setting disagrees with the video flags')
    passes = gen.get('requested_passes') or {}
    mode = 'unknown'
    if passes.get('script_discovery') and passes.get('script_contract'):
        raise ValueError('Ambiguous automatic and configured script provenance')
    if passes.get('script_discovery'):
        mode = 'auto'
    elif passes.get('script_contract'):
        mode = 'configured'
    elif passes and not passes.get('script_calls'):
        mode = 'off'
    return {
        'script_mode': mode,
        'script_config_present': passes.get('script_config_present'),
        'game_hle': passes.get('game_hle'),
        'video_mode': features.get('video_mode'),
        'race_lcd': features.get('race_lcd', 'single'),
        'mode7_tile0_repeat': repeat,
        'startup_upload_mode': features.get('startup_upload_mode'),
        'manual_startup_upload': features.get('manual_startup_upload'),
        'startup_upload_offer': gen.get('startup_upload_offer'),
        'sound_delay_hook': features.get('sound_delay'),
        'dsp1_device_hle': gen.get('dsp1_hle'),
        'manual_rear_hle': passes.get('manual_rear_hle'),
        'public_race_hooks': len(gen['race_hle']) if 'race_hle' in gen else None,
        'compiler_source': passes.get('compiler_source_identity'),
        'generated_sha256': meta.get('generated_sha256'),
        'script_header_sha256': passes.get('script_calls'),
        'discovery_sha256': passes.get('script_discovery'),
        'contract_sha256': passes.get('script_contract'),
        'source_identity': meta.get('source_identity'),
        'target_policy': meta.get('effective_policy'),
        'guest_level': passes.get('guest_level'),
        'drop_unreached': passes.get('drop_unreached'),
        'fit_header_sha256': (meta.get('fit') or {}).get('header_sha256'),
        'program_report_sha256': (meta.get('fit') or {}).get('report_sha256'),
        'scene_compiler_flags': meta.get('scene_compiler_flags'),
        'linked_memory': meta.get('linked_memory'),
        'runner_sha256': runner_hash,
        'ram_mib': 4, 'jit': False, 'cache': 'timed',
        'ordered_checkpoints': LAST,
    }


REAR_INPUT = '7d28c5e6d9d7ecbb677d8d4c3a3db9adbd9738f226038bbab88506c6efe3cfeb'
REAR_TARGET_MS = 15.585421


def rear_gate(normal, rear):
    """Keep the original camera regression independent of upload and full HLE tests."""
    if not normal.get('cartridge_sha256') or normal['cartridge_sha256'] != rear.get('cartridge_sha256'):
        raise ValueError('Both views must use the same base cartridge')
    p = normal['provenance']
    if p != rear['provenance']:
        raise ValueError('Different builds or runners')
    if p.get('mode7_tile0_repeat') is not False:
        raise ValueError('The original rear-view timing target requires tile-zero repeat off')
    required = dict(script_mode='auto', script_config_present=False, contract_sha256=None,
                    game_hle=True, public_race_hooks=65, manual_rear_hle=False,
                    sound_delay_hook=True, dsp1_device_hle=True, startup_upload_mode='manual',
                    manual_startup_upload=True, startup_upload_offer='ordinary',
                    ram_mib=4, jit=False, cache='timed', ordered_checkpoints=LAST)
    for k, v in required.items():
        if k not in p or p[k] != v:
            raise ValueError(f'Ineligible control for the rear regression: {k}')
    for k in ('runner_sha256', 'discovery_sha256', 'script_header_sha256', 'generated_sha256'):
        if not p.get(k):
            raise ValueError(f'No provenance for {k}')
    for data, view, inputs, digest in ((normal,'map',REPLAY,WRAM),(rear,'rear',REAR_INPUT,REAR_WRAM)):
        if data['view'] != view or data['recording_sha256'] != inputs or data['wram_sha256'] != digest:
            raise ValueError(f'Wrong {view} input or ordered state')
        window = data['after_switch']
        if (window['start'], window['end'], window['frames']) != (1650, 7308, 5658):
            raise ValueError('Wrong timing window')
        if not (0 < window.get('model_mean_ms', 0) < float('inf')):
            raise ValueError('Expected positive, finite mean modeled ARM9 work')
    ms = rear['after_switch']['model_mean_ms']
    return dict(scope='Rear-view regression only, earlier hooks enabled',
                ordered_checkpoints_per_view=LAST, target_ms=REAR_TARGET_MS,
                rear_ms=ms, map_ms=normal['after_switch']['model_mean_ms'],
                delta_ms=round(ms-REAR_TARGET_MS,6), passed=ms <= REAR_TARGET_MS)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('cartridge', type=Path, nargs='?', help='Defaults to the local make debug output')
    parser.add_argument('--recording', type=Path, help='Local race-finish.rec for a standard debug cartridge')
    parser.add_argument('--rear-view', action='store_true', help='Press X during the race and verify the rear view')
    parser.add_argument('--runner', type=Path, default=ROOT.parent/'melonDS-bigram/build-core/melonds-stock')
    parser.add_argument('--rear-gate', nargs=2, type=Path, metavar=('MAP_JSON','REAR_JSON'),
                        help='Check both replay results against the original rear-view target')
    args = parser.parse_args()
    if args.rear_gate:
        try:
            verdict = rear_gate(*(json.loads(p.read_text()) for p in args.rear_gate))
        except (KeyError, ValueError) as err:
            parser.error(str(err))
        print(json.dumps(verdict, indent=2))
        raise SystemExit(0 if verdict['passed'] else 1)
    if Path.cwd() != ROOT:
        parser.error('Run the check from the SMKDS project root')
    if args.rear_view and not args.recording:
        parser.error('--rear-view requires --recording')
    nds = (args.cartridge or ROOT/'build/debug/SMKDS.nds').resolve()
    nm = nds.with_suffix('.arm9.nm')
    meta = json.loads(nds.with_suffix('.build.json').read_text())
    features = meta['features']
    if not args.recording and not meta['replay_sha256']:
        parser.error('Supply the original Grand Prix input with --recording')
    if (meta['replay_sha256'] != (None if args.recording else REPLAY)
            or (args.recording and not features['rom_embedded'])
            or features['ram_mib'] != 4 or features['hardware_trace']
            or not isinstance(features.get('mode7_tile0_repeat'), bool)
            or not meta['scene_profile']['balanced']):
        parser.error('Expected the uninstrumented, balanced 4 MiB race-finish replay cartridge')
    for path, key in ((nds, meta['sha256']), (nm, meta['arm9_symbols']['sha256'])):
        if sha256(path.read_bytes()).hexdigest() != key:
            parser.error(f'{path} does not match the build manifest')
    origin = provenance(meta, sha256(args.runner.resolve().read_bytes()).hexdigest())
    symbols = {fields[-1]: '0x'+fields[0] for line in nm.read_text().splitlines()
               if len(fields := line.split()) >= 3}
    with scratch_dir(prefix='smk-race-') as scratch:
        info = dict(cartridge_sha256=meta['sha256'], view='rear' if args.rear_view else 'map',
                    provenance=origin)
        if args.recording:
            recording = race_input(args.recording, args.rear_view)
            image = with_replay(nds.read_bytes(), recording)
            nds = Path(scratch)/'SMKDS.nds'
            nds.write_bytes(image)
            info.update(recording_sha256=sha256(recording).hexdigest(),
                        replay_cartridge_sha256=sha256(image).hexdigest())
        trace = Path(scratch)/'guest.csv'
        # Both automatic builds reach the same 9,296 guest checkpoints
        # within this limit. Keep the timing window fixed for comparisons.
        info['display_frame_limit'] = 14400
        result = subprocess.run([args.runner.resolve(), nds, '--ram', '0', '--no-jit',
            '--arm9-cache', 'timed', '--fast', '--headless', '--frames', str(info['display_frame_limit']),
            '--guest-csv', trace, '--guest-frame-pc', symbols['RtlRunFrame'],
            '--guest-wram', symbols['g_ram'], '--cache-counter', symbols['g_smk_frame']],
            cwd=scratch, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        if (result.returncode or 'main RAM 4 MB (mask 003FFFFF), JIT off' not in result.stdout
                or '[arm9-cache timed]' not in result.stdout):
            raise SystemExit('Stock timed interpreter run failed\n' + result.stdout[-1600:])
        print(json.dumps(dict(**info, **verify(trace, args.rear_view)), indent=2))


if __name__ == '__main__':
    main()
