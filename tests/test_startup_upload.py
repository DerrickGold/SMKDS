import copy
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
import check_startup_upload as check


def controls():
    common = dict(checkpoints=64, ordered_wram='1' * 64, settings={'compiler_source':'fixed'},
                  queue={'ordered_sha256':'2' * 64})
    return [dict(copy.deepcopy(common), mode=mode, boot_cycles=cycles,
                 generated='stream' if mode == 'auto' else 'ordinary',
                 entries=dict(RtlRunFrame=2, **hits)) for mode, cycles, hits in (
        ('scalar', 100, {'TransferPackets':0}),
        ('manual', 10, {'StartupUpload':6, 'TransferPackets':5}),
        ('auto', 28, {'offer_ipl_stream.constprop.0':6, 'TransferPackets':5}))]


class UploadTests(unittest.TestCase):
    def test_linker_path_changes_keep_arguments(self):
        def run(suffix, arg):
            return check.build_settings(dict(
                scene_profile=dict(preset='stock', graph_sha256=suffix, reference_elf_sha256=suffix),
                override_values=dict(SNESDS_LDFLAGS=f'-Wl,@/tmp/smk-scene-pages-{suffix}/balanced/imports.rsp {arg}')))
        a,b = run('a','-Os'),run('b','-Os')
        self.assertEqual(a[:2], b[:2])
        self.assertNotEqual(a[2], b[2])
        self.assertNotEqual(a[:2], run('b','-O2')[:2])

    def test_scope_and_denominator(self):
        a,b,c = controls()
        self.assertEqual(check.summarize([a,b,c])['recovery_percent'], 80)
        a['boot_cycles'] = b['boot_cycles']
        self.assertIsNone(check.summarize([a,b,c])['recovery_percent'])
        with self.assertRaises(ValueError):
            check.summarize([b,a,c])

    def test_arm7_image_changes(self):
        image = bytearray(1024)
        image[0x30:0x34] = (512).to_bytes(4, 'little')
        image[0x3c:0x40] = (128).to_bytes(4, 'little')
        before = check.arm7_digest(image)
        image[600] = 1
        self.assertNotEqual(before, check.arm7_digest(image))
        with self.assertRaises(ValueError):
            check.arm7_digest(image[:600])

    def test_execution_required(self):
        arms = controls()
        del arms[0]['entries']['TransferPackets']
        with self.assertRaises(ValueError):
            check.summarize(arms)
        for key in ('offer_ipl_stream.constprop.0', 'TransferPackets', 'RtlRunFrame'):
            arms = controls()
            arms[2]['entries'][key] = 0
            with self.assertRaises(ValueError):
                check.summarize(arms)
        arms = controls()
        arms[0]['entries']['StartupUpload'] = 1
        with self.assertRaises(ValueError):
            check.summarize(arms)

    def test_only_matched_controls(self):
        for index, value in ((1,'new'), (2,'ordinary')):
            arms = controls()
            arms[index]['generated'] = value
            with self.assertRaisesRegex(ValueError, 'identical scalar/manual'):
                check.summarize(arms)
        for key in ('settings','queue','ordered_wram','checkpoints'):
            arms = controls()
            arms[2][key] = 'other'
            with self.assertRaises(ValueError):
                check.summarize(arms)

    def test_schedule_includes_value_timing_and_order(self):
        with TemporaryDirectory() as tmp:
            data = Path(tmp)/'ports.csv'
            rows = ['0,1,10,10','1,2,10,10','2,4,11,11','3,0,11,12']
            def capture(lines):
                data.write_text('port,value,target,visible\n'+'\n'.join(lines)+'\n')
                return check.schedules(data)
            ref = capture(rows)
            for line in ('0,2,10,10','0,1,9,10','0,1,10,11'):
                self.assertNotEqual(capture([line]+rows[1:]), ref)
            self.assertNotEqual(capture(rows[::-1]), ref)
            with self.assertRaises(ValueError):
                capture(rows[:-1])

    def test_repeated_boundary_rejected(self):
        sample = dict(boundary='0', counter='0', wram_fnv64='0'*16)
        with self.assertRaises(ValueError):
            check.history([sample, sample], 1)
