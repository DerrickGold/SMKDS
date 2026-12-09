"""Exercise the host-side race checker without an emulator or retail assets."""
import csv
from hashlib import sha256
from pathlib import Path
import struct
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
import check_stock_race as race


class StockRaceTests(unittest.TestCase):
    def test_camera_regression_is_separate_from_upload_and_full_hle(self):
        import copy
        p = dict(script_mode='auto', script_config_present=False, contract_sha256=None,
                 game_hle=True, public_race_hooks=65, manual_rear_hle=False, sound_delay_hook=True,
                 dsp1_device_hle=True, startup_upload_mode='manual', manual_startup_upload=True,
                 startup_upload_offer='ordinary', mode7_tile0_repeat=False, ram_mib=4, jit=False, cache='timed',
                 ordered_checkpoints=race.LAST, runner_sha256='stock', discovery_sha256='report',
                 script_header_sha256='header', generated_sha256='gen')
        normal = dict(view='map', provenance=p, recording_sha256=race.REPLAY,
                      wram_sha256=race.WRAM, cartridge_sha256='base',
                      after_switch=dict(start=1650,end=7308,frames=5658,model_mean_ms=14))
        rear = copy.deepcopy(normal)
        rear.update(view='rear',recording_sha256=race.REAR_INPUT,wram_sha256=race.REAR_WRAM)
        rear['after_switch']['model_mean_ms'] = race.REAR_TARGET_MS
        self.assertTrue(race.rear_gate(normal, rear)['passed'])
        rear['after_switch']['model_mean_ms'] += 0.000001
        self.assertFalse(race.rear_gate(normal, rear)['passed'])
        for key, invalid in [('mode7_tile0_repeat', True), ('mode7_tile0_repeat', None),
                             ('script_config_present', True), ('startup_upload_mode', 'auto'),
                             ('manual_startup_upload', False), ('game_hle', False),
                             ('public_race_hooks', 0), ('ordered_checkpoints', 9295)]:
            bad_a, bad_b = copy.deepcopy(normal), copy.deepcopy(rear)
            bad_a['provenance'][key] = bad_b['provenance'][key] = invalid
            with self.assertRaises(ValueError):
                race.rear_gate(bad_a,bad_b)
        with self.assertRaises(ValueError):
            race.rear_gate(normal, dict(rear,cartridge_sha256='other'))
        with self.assertRaises(ValueError):
            race.rear_gate(normal, dict(rear,wram_sha256=race.WRAM))

    def test_tile_repeat_is_reported_and_matches_the_build_flags(self):
        self.assertIsNone(race.provenance({}, 'runner')['mode7_tile0_repeat'])
        for repeat in (True, False):
            flags = ['-DSNESDS_RASTER_ROW_INDEX=1']
            if repeat:
                flags.append('-DSNESDS_VIDEO_M7_TILE0=1')
            features = dict(video_mode='indexed', mode7_tile0_repeat=repeat, video_flags=flags)
            data = race.provenance(dict(features=features), 'runner')
            self.assertIs(data['mode7_tile0_repeat'], repeat)
            self.assertEqual(data['video_mode'], 'indexed')
            features['mode7_tile0_repeat'] = not repeat
            with self.assertRaisesRegex(ValueError, 'tile-zero'):
                race.provenance(dict(features=features), 'runner')

    def test_game_hooks_are_distinct_from_device_emulation(self):
        meta = {'generation': {'requested_passes': {'game_hle': False, 'manual_rear_hle': False},
                               'race_hle': {}, 'dsp1_hle': True, 'startup_upload_offer': 'compared'},
                'features': {'sound_delay': False, 'startup_upload_mode': 'auto', 'manual_startup_upload': False}}
        origin = race.provenance(meta, 'runner')
        self.assertIs(origin['game_hle'], False)
        self.assertEqual(origin['public_race_hooks'], 0)
        self.assertIs(origin['sound_delay_hook'], False)
        self.assertEqual(origin['startup_upload_mode'], 'auto')
        self.assertIs(origin['manual_startup_upload'], False)
        self.assertEqual(origin['startup_upload_offer'], 'compared')
        self.assertIsNone(race.provenance({}, 'runner')['manual_startup_upload'])
        self.assertIs(origin['dsp1_device_hle'], True)
        self.assertIsNone(race.provenance({}, 'runner')['game_hle'])

    def test_provenance_separates_generator_platform_and_runner(self):
        self.assertEqual(race.provenance({}, 'runner')['script_mode'], 'unknown')
        passes = {'script_calls': 'header', 'script_discovery': 'auto-report',
                  'guest_level': 'O2', 'drop_unreached': True,
                  'manual_rear_hle': False, 'compiler_source_identity': {'sha256': 'tool'}}
        meta = {'generation': {'requested_passes': passes, 'race_hle': {'abc': 'hook'}},
                'fit': {'report_sha256': 'guest', 'header_sha256': 'placement'},
                'generated_sha256': 'emitted', 'effective_policy': {'packed_executor': 'test'}}
        data = race.provenance(meta, 'runner')
        self.assertEqual(data['script_mode'], 'auto')
        self.assertIs(data['manual_rear_hle'], False)
        self.assertEqual(data['public_race_hooks'], 1)
        self.assertEqual(data['generated_sha256'], 'emitted')
        self.assertEqual(data['guest_level'], 'O2')
        self.assertTrue(data['drop_unreached'])
        self.assertEqual(data['program_report_sha256'], 'guest')
        self.assertEqual(data['fit_header_sha256'], 'placement')
        self.assertEqual(data['target_policy'], meta['effective_policy'])
        self.assertEqual(data['ordered_checkpoints'], race.LAST)
        self.assertEqual(data['runner_sha256'], 'runner')
        passes['script_contract'] = 'manual'
        with self.assertRaisesRegex(ValueError, 'Ambiguous'):
            race.provenance(meta, 'runner')
        del passes['script_discovery']
        self.assertEqual(race.provenance(meta, 'runner')['script_mode'], 'configured')

    def test_rear_press_changes_only_x_in_memory(self):
        data = b''.join(struct.pack('<II', i, 0x81) for i in range(1600))
        with TemporaryDirectory() as folder, patch.object(race, 'REPLAY', sha256(data).hexdigest()):
            path = Path(folder)/'recording'
            path.write_bytes(data)
            self.assertEqual(race.race_input(path, False), data)
            modified = race.race_input(path, True)
            self.assertEqual(path.read_bytes(), data)
            for i, (index, pad) in enumerate(struct.iter_unpack('<II', modified)):
                self.assertEqual(index, i)
                self.assertEqual(pad, 0x281 if 1570 <= i < 1576 else 0x81)
            path.write_bytes(modified)
            with self.assertRaisesRegex(ValueError, 'original'):
                race.race_input(path, True)

    def test_replay_uses_only_spare_table_space_and_appends_input(self):
        base = bytearray(4096)
        names = b'\x08\0\0\0\0\0\x01\0\x13ir-0123456789ab.bin\x09pages.bin\x07rom.sfc\0'
        struct.pack_into('<4I', base, 64, 1024, len(names), 1536, 24)
        base[1024:1024+len(names)] = names
        base[1560:1568] = b'NitroFS!'
        struct.pack_into('<H', base, 0x15e, race._crc16(base[:0x15e]))
        original = bytes(base)
        out = race.with_replay(base, b'test')
        self.assertEqual(base, original)
        self.assertEqual(out[512:1024], base[512:1024])
        self.assertEqual(out[1576:4096], base[1576:])
        self.assertEqual(out[4096:4100], b'test')
        self.assertEqual(struct.unpack_from('<II', out, 1560), (4096, 4100))
        self.assertEqual(out[1568:1576], b'NitroFS!')
        self.assertEqual(struct.unpack_from('<H', out, 0x15e)[0], race._crc16(out[:0x15e]))
        self.assertEqual(len(out) % 512, 0)
        for offset in (0x15e, 1024+len(names), 1568):
            changed = bytearray(original)
            changed[offset] ^= 1
            with self.assertRaises(ValueError):
                race.with_replay(changed, b'test')
        with self.assertRaises(ValueError):
            race.with_replay(out, b'test')

    def test_missed_refresh_counts_towards_guest_fps(self):
        rows = [dict(arm9_timestamp=t, display_frame=v, i_miss=i, read_miss=0, write_miss=0)
                for i, (t, v) in enumerate(((0, 0), (1120380, 1), (3361140, 3)))]
        result = race.measure(rows, 0, 2)
        self.assertEqual(result['frames'], 2)
        self.assertEqual(result['extra_refreshes'], 1)
        self.assertNotIn('model_mean_ms', result)
        self.assertAlmostEqual(result['guest_fps'], 2*race.DISPLAY_HZ/3, places=4)
        self.assertAlmostEqual(result['p95_ms'], 2000/race.DISPLAY_HZ, places=4)
        self.assertEqual(result['misses_per_frame']['i_miss'], 1)

    def test_model_clock_is_distinct_from_elapsed_time(self):
        rows = [dict(arm9_timestamp=i * 1120380, display_frame=i, model_cycles=m,
                     i_miss=0, read_miss=0, write_miss=0)
                for i, m in enumerate((0, 20, 500020, 1200020))]
        result = race.measure(rows, 1, 3)
        self.assertEqual(result['extra_refreshes'], 0)
        self.assertEqual(result['model_mean_ms'], round(600000000 / race.ARM9_HZ, 6))
        self.assertEqual(result['model_p95_ms'], round(700000000 / race.ARM9_HZ, 6))
        self.assertLess(result['model_mean_ms'], result['mean_ms'])
        rows[3]['model_cycles'] = 0
        with self.assertRaisesRegex(ValueError, 'model clock'):
            race.measure(rows, 1, 3)

    def test_history_includes_finish_and_rejects_missing_boundaries(self):
        hashes = [f'{i:016x}' for i in range(race.LAST+1)]
        golden = sha256('\n'.join(hashes[1:]).encode()).hexdigest()
        with TemporaryDirectory() as folder, patch.object(race, 'WRAM', golden):
            path = Path(folder)/'guest.csv'
            def write(skip=None):
                with path.open('w', newline='') as stream:
                    writer = csv.writer(stream)
                    writer.writerow('boundary counter display_frame arm9_timestamp i_miss read_miss write_miss wram_fnv64'.split())
                    for i, value in enumerate(hashes):
                        if i != skip:
                            writer.writerow((i, i, i, i*1120380, 0, 0, 0, value))
            write()
            self.assertEqual(race.verify(path)['race']['frames'], 5808)
            with self.assertRaisesRegex(ValueError, 'WRAM history'):
                race.verify(path, rear=True)
            with patch.object(race, 'REAR_WRAM', golden):
                self.assertEqual(race.verify(path, rear=True)['after_switch']['frames'], 5658)
            hashes[-1] = 'ffffffffffffffff'
            write()
            with self.assertRaisesRegex(ValueError, 'WRAM history'):
                race.verify(path)
            write(skip=3500)
            with self.assertRaisesRegex(ValueError, 'stopped before'):
                race.verify(path)
