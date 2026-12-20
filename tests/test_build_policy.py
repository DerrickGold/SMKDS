"""Build-policy compatibility tests. No retail ROM, compiler build or emulator."""
import json
import hashlib
from argparse import Namespace
from pathlib import Path
import struct
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
import build_nds
import build_scene_nds as scene
import dsp1_math
import nds_paths
from build_scene_nds import (DTCM_SECONDARY_COUNT, ITCM_HANDLER_COUNT, can_reuse_reference, generate_race,
                             hardware_trace_flags, index_banks, partition_files, plan_itcm, trial_environment,
                             parse_scene_args, resolve_scene_profile, scene_memory_layout,
                             validate_executor_placement, validate_runtime_layout)
from nds_build_manifest import (check_course_dispatch, check_guest_level, check_no_game_hooks, check_race_hle,
                                race_hle_entries, validate_scene_generation)
from nds_build_manifest import effective_policy, generation_evidence, itcm_report, linked_memory


class SceneHeapTests(unittest.TestCase):
    def test_heap_check_only_deferred_for_reference_and_scene_links(self):
        env = {'SNESDS_ARM9_PROVISIONAL': '1'}
        for reference, sizing, expected in ((True, False, '1'), (False, True, '1'), (False, False, '0')):
            with patch('build_nds.subprocess.run') as run:
                build_nds.link_arm9(Path('.'), env, link_only=reference, scene_sizing=sizing)
                self.assertEqual(run.call_args.kwargs['env']['SNESDS_ARM9_PROVISIONAL'], expected)
                self.assertTrue(run.call_args.kwargs['check'])
                self.assertEqual(env, {'SNESDS_ARM9_PROVISIONAL': '1'})

    def setUp(self):
        self.origin = scene.SCENE_END - 3 * 24 * 1024
        self.need = 240527 + 2056
        self.linked = {
            '__end__': (self.origin - 244072, 0, 'A'),
            '__snesds_heap_limit': (self.origin, 0, 'A'),
            '__snesds_boot_heap_runtime': (240527, 0, 'A'),
            '__snesds_boot_heap_smk_sram': (2056, 0, 'A'),
            '__snesds_boot_heap_local': (10000, 0, 'a'),
            '__snesds_boot_heap_data': (0x02000000, 4, 'D'),
        }

    def test_size_for_boot_allocations_and_check_relink(self):
        capacity = scene.scene_slot_capacity(self.linked)
        self.assertEqual(capacity, 20 * 1024)
        heap = dict(free=244072, need=self.need)
        with self.assertRaisesRegex(ValueError, 'first scene slot'):
            scene.check_scene_heap(self.linked, capacity, heap)
        new_origin = self.origin + 12 * 1024
        self.linked['__snesds_heap_limit'] = (new_origin, 0, 'A')
        heap['free'] += 12 * 1024
        self.assertEqual(scene.check_scene_heap(self.linked, capacity, heap), new_origin)
        heap['need'] = heap['free'] - scene.HEAP_MARGIN + 1
        with self.assertRaisesRegex(ValueError, 'after boot'):
            scene.check_scene_heap(self.linked, capacity, heap)

    def test_full_slots_at_budget_and_rounding_below(self):
        end = self.origin - self.need - scene.HEAP_MARGIN
        for delta, kib in ((-4096, 24), (0, 24), (1, 23), (3072, 23), (3073, 22)):
            with self.subTest(delta=delta):
                self.linked['__end__'] = (end + delta, 0, 'A')
                self.assertEqual(scene.scene_slot_capacity(self.linked), kib * 1024)

    def test_refuse_impossible_or_unknown_startup_budget(self):
        self.linked['__end__'] = (scene.SCENE_END - self.need, 0, 'A')
        with self.assertRaisesRegex(ValueError, 'No room'):
            scene.scene_slot_capacity(self.linked)
        for part in ('runtime', 'smk_sram'):
            linked = self.linked.copy()
            del linked['__snesds_boot_heap_' + part]
            with self.assertRaisesRegex(ValueError, part):
                scene.scene_slot_capacity(linked)


class BuildPolicyTests(unittest.TestCase):
    def test_course_dispatch_checks_linked_16bit_targets(self):
        rom = bytearray(0x80000)
        struct.pack_into('<11H', rom, 0xdd35, *range(10, -1, -1))
        for base in (0xe0bc, 0xe0d8, 0xe2c3, 0xe3bc, 0xe3d8, 0xe582, 0xe63c, 0xe716, 0xed2b):
            struct.pack_into('<13H', rom, base, 0xc309, 0xdd35, *([0xf000] * 11))
        # The two interior entry points each appear in just one distance band.
        struct.pack_into('<H', rom, 0xe716 + 4 + 2*4, 0xf002)
        struct.pack_into('<H', rom, 0xe3bc + 4 + 2*10, 0xf004)
        struct.pack_into('<3H', rom, 0xf000, 0xbc8b, 0xbc93, 0xbc0f)
        struct.pack_into('<6H', rom, 0xe1b5, *([0xe1e0] * 6))
        for base in (0xd746, 0xd786, 0xd7c6, 0xd806, 0xd885, 0xd8f9):
            struct.pack_into('<8H', rom, 0x40000 + base, 0, 1, 1, 1, 0, 2, 2, 2)
        cart = bytearray(0x300)
        struct.pack_into('<4I', cart, 0x20, 0x200, 0, 0x02000000, 0x100)
        targets = (0x80bc0f, 0x80bc8b, 0x80bc93, 0x80e1e0, 0x840001, 0x840002)
        symbols = f'02000010 {20*len(targets):08x} R g_dispatch_table\n'
        for i, pc in enumerate(targets):
            struct.pack_into('<5I', cart, 0x210 + 20*i, pc, 1, 1, 1, 1)
        self.assertEqual(check_course_dispatch(rom, cart, symbols),
                         dict(sprite_slots=99, object_states=6, sound_slots=36, unique_targets=len(targets)))
        for i in range(len(targets)):
            with self.subTest(pc=targets[i]):
                broken = cart.copy()
                struct.pack_into('<I', broken, 0x210 + 20*i + 4, 0)
                with self.assertRaisesRegex(ValueError, f'{targets[i] & 0xffff:04X}'):
                    check_course_dispatch(rom, broken, symbols)
        with self.assertRaisesRegex(ValueError, 'bounds'):
            check_course_dispatch(rom, cart[:0x230], symbols)

    def test_dsp_math_all_words_without_firmware(self):
        with TemporaryDirectory() as folder:
            words = dsp1_math.compile_words(Path(folder))
            self.assertEqual(len(words), 2048)
            self.assertEqual(hashlib.sha256(words).hexdigest(),
                             '0b5da6533e55852ee8fc397977ec5576c5b9f1fb2e05656d8f87123a121b076e')
            with self.assertRaises(ValueError):
                dsp1_math.verify(Path(folder), bytes(8192))

    def test_dsp_math_replaces_only_the_expected_initializer(self):
        text = 'static const uint16_t kData[1024] = {' + ' 0xaaaa,' * 1024 + '};'
        with TemporaryDirectory() as folder:
            path = Path(folder) / 'dsp1_program.c'
            for invalid in ['', text + text, text.replace('0xaaaa,', '', 1)]:
                path.write_text(invalid)
                with self.assertRaises(ValueError):
                    dsp1_math.install(path)
                self.assertEqual(path.read_text(), invalid)
            path.write_text(text + 'int read(int i) { return kData[i]; }')
            dsp1_math.install(path)
            self.assertIn('void SmkInitDspMath(void)', path.read_text())
            self.assertIn('return kData[i];', path.read_text())
            self.assertNotIn('0xaaaa', path.read_text())

    def test_project_build_paths(self):
        with TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            build = root / 'build'
            build.mkdir()
            (build / 'link').symlink_to(root, target_is_directory=True)
            with patch.object(nds_paths, 'PROJECT', root):
                self.assertEqual(nds_paths.build_path('build/debug'), build / 'debug')
                self.assertEqual(nds_paths.build_path(build / 'release'), build / 'release')
                for unsafe in ('build/../outside', root / 'build-other', 'build/link/other'):
                    with self.assertRaises(ValueError):
                        nds_paths.build_path(unsafe)
                with nds_paths.scratch_dir('check-') as work:
                    self.assertEqual(Path(work).parents[1], build)
                self.assertFalse(Path(work).exists())

    def test_linked_memory_accepts_exact_kilobytes(self):
        log = "ewram: 2 MB   3 MB\n   itcm: 31 KB   32 KB\n   dtcm: 13408 B 16 KB\n"
        self.assertEqual(linked_memory(log, {}), {'ewram': 2097152, 'itcm': 31744, 'dtcm': 13408})

    def test_scene_stack_reservations(self):
        header = ('#define SNESDS_STOCK_HEAP_END SNESDS_STOCK_ROM_CACHE2_ADDR\n'
                  '#define SNESDS_STOCK_ROM_CACHE_SIZE (320u * 1024u - SNESDS_STOCK_IR_CACHE_SIZE)')
        normal, end = scene_memory_layout(header, 73728, False)
        self.assertEqual(end, 'SNESDS_STOCK_ROM_CACHE2_ADDR')
        self.assertNotIn('SMK_DTCM_STACK_PROBE', normal)
        self.assertIn('(SNESDS_STOCK_ROM_CACHE2_ADDR - 73728u)', normal)
        trial, end = scene_memory_layout(header, 73728, True)
        self.assertEqual(end, 'SNESDS_SHARED_ARM7')
        self.assertIn('(SNESDS_SHARED_ARM7 - 73728u)', trial)
        self.assertIn('SMK_DTCM_STACK_PROBE 1', trial)
        self.assertIn('288u * 1024u', trial)
        self.assertIn('SNESDS_STOCK_ROM_CACHE2_SIZE (32u * 1024u)', trial)
        with self.assertRaisesRegex(ValueError, 'Unexpected stock memory layout'):
            scene_memory_layout(header.replace('320u', '256u'), 73728, True)

    def test_semantic_passes_reach_census_and_emission(self):
        with TemporaryDirectory() as folder:
            root = Path(folder); (root/'recomp').mkdir(); (root/'observed').mkdir()
            (root/'smk.sfc').write_bytes(bytes(65536))
            commands=[]
            def run(command, **kwargs):
                commands.append([str(x) for x in command])
                if '--region-report' in command:
                    Path(command[command.index('--region-report')+1]).write_text('{}')
            with patch.object(build_nds, 'ROOT', root), patch.object(build_nds.subprocess, 'run', run), \
                 patch.object(build_nds, 'native_blocks', return_value=({0x808000},1)):
                build_nds.generate(root/'upstream',root/'generated',1,True,
                    packed_ir=True,graph_race=True,packed_speed=True,tuned_ir=True,
                    projection_ir=True,native_hotpaths=True,compact_nz=True,compact_alu='both')
            calls=[c for c in commands if 'regen' in c]
            self.assertEqual(len(calls),2)
            for flag in ('--experimental-tuned-ir','--experimental-dsp1-projection-ir',
                         '--experimental-native-hotpaths','--experimental-packed-pairs',
                         '--experimental-inline-packed-dispatch','--experimental-compact-nz',
                         '--experimental-compact-alu=both'):
                self.assertTrue(all(flag in c for c in calls),flag)
            self.assertTrue((root/'generated/region-report.json').is_file())

    def test_race_hle_checks_guard_and_call_in_each_wide_entry(self):
        body = """RecompReturn bank_80_C7BA_M0X0(CpuState *cpu) {
  if (SmkProjectReady(cpu, _compiled_entry)) {
    RecompReturn _r = SmkProject(cpu, _compiled_entry);
  }
}
"""
        with TemporaryDirectory() as folder:
            config = Path(folder)/'hooks'
            config.write_text("hle_func_if C7BA SmkProject SmkProjectReady source\n")
            check_race_hle(race_hle_entries(body), config)
            for other in (body.replace('M0X0', 'M0X1'), body.replace('C7BA', 'C7F2'),
                          body.replace('SmkProjectReady', 'SmkClipReady')):
                with self.assertRaisesRegex(ValueError, 'Regenerate'):
                    check_race_hle(race_hle_entries(other), config)

    def test_race_hle_checks_banks_even_at_the_same_address(self):
        wrapper = """RecompReturn bank_80_8200_M0X0(CpuState *cpu) {
  if (SmkFirstReady(cpu, _compiled_entry)) {
    RecompReturn _r = SmkFirst(cpu, _compiled_entry);
  }
}
"""
        other = wrapper.replace("bank_80", "bank_81").replace("SmkFirst", "SmkSecond")
        with TemporaryDirectory() as folder:
            config = Path(folder)/'nds-race.hle'
            config.write_text("hle_func_if 8200 SmkFirst SmkFirstReady source\n")
            sibling = config.with_name('nds-race-81.hle')
            sibling.write_text("hle_func_if 8200 SmkSecond SmkSecondReady source\n")
            entries = race_hle_entries(wrapper + other)
            self.assertEqual(entries, {'8200': 'SmkFirst', '818200': 'SmkSecond'})
            check_race_hle(entries, config)
            for changed in ('', other.replace('_81_', '_82_'), other.replace('M0X0', 'M1X0')):
                with self.assertRaisesRegex(ValueError, 'Regenerate'):
                    check_race_hle(race_hle_entries(wrapper + changed), config)
            for bank in ('80', '81-copy', 'xyz'):
                bad = config.with_name(f'nds-race-{bank}.hle')
                bad.write_text(sibling.read_text())
                with self.assertRaisesRegex(ValueError, 'filename'):
                    check_race_hle(entries, config)
                bad.unlink()

    def test_restart_points_need_matching_conditional_wrappers(self):
        with TemporaryDirectory() as folder:
            config = Path(folder)/'hooks'
            entries = {'BAE9': 'SmkWalk'}
            hook = "hle_func_if BAE9 SmkWalk SmkWalkReady source\n"
            restart = "func bank_80_BAE9 BAE9\n"
            config.write_text(restart + hook)
            check_race_hle(entries, config)
            for bad in (restart * 2, 'func Other BAE9\n', 'func bank_80_BB7E BB7E\n'):
                config.write_text(bad + hook)
                with self.assertRaises(ValueError):
                    check_race_hle(entries, config)

    def test_grid_resume_requires_a_wide_dispatch_slot(self):
        with TemporaryDirectory() as folder:
            config, table = Path(folder)/'hooks', Path(folder)/'dispatch_v2.c'
            hook = "hle_func_if A2A3 SmkGrid SmkGridReady source\n"
            resume = "func bank_80_A2C4 A2C4 entry_mx:0,0\n"
            entries = {'A2A3': 'SmkGrid'}
            config.write_text(hook + resume)
            table.write_text("    { 0x80A2C4u, { bank_80_A2C4_M0X0, NULL, NULL, NULL } },")
            check_race_hle(entries, config, table)
            for bad in ('', resume * 2, resume.replace('0,0', '1,0')):
                config.write_text(hook + bad)
                with self.assertRaises(ValueError):
                    check_race_hle(entries, config, table)
            config.write_text(hook + resume)
            table.write_text("    { 0x80A2C4u, { NULL, NULL, bank_80_A2C4_M1X0, NULL } },")
            with self.assertRaisesRegex(ValueError, '16-bit dispatch'):
                check_race_hle(entries, config, table)

    def test_hookless_race_preserves_restart_and_resume_slots(self):
        with TemporaryDirectory() as folder:
            config, table = Path(folder)/'nds-race.hle', Path(folder)/'dispatch_v2.c'
            config.write_text("func bank_80_BAE9 BAE9\n"
                              "hle_func_if BAE9 SmkWalk SmkWalkReady source\n"
                              "func bank_80_A2C4 A2C4 entry_mx:0,0\n"
                              "hle_func_if A2A3 SmkGrid SmkGridReady source\n")
            rows = ["    { 0x80BAE9u, { bank_80_BAE9_M0X0, NULL, NULL, NULL } },",
                    "    { 0x80A2C4u, { bank_80_A2C4_M0X0, NULL, NULL, NULL } },"]
            table.write_text('\n'.join(rows))
            check_race_hle({}, config, table, enabled=False)
            with self.assertRaises(ValueError):
                check_race_hle({'BAE9': 'SmkWalk', 'A2A3': 'SmkGrid'}, config, table, enabled=False)
            for only_row in rows:
                table.write_text(only_row)
                with self.assertRaisesRegex(ValueError, '16-bit dispatch'):
                    check_race_hle({}, config, table, enabled=False)

    def _script_build(self, root, mode, *, regions=True, game_hle='1', header='/* generated */',
                      report='{"mode":"auto", "admitted_roots":3}'):
        cfg = root / 'recomp'
        cfg.mkdir()
        (root / 'smk.sfc').write_bytes(bytes(65536))
        for name in ('bank81.cfg', 'nds-race.hle', 'nds-race-81.hle'):
            (cfg / name).write_bytes((build_nds.ROOT / 'recomp' / name).read_bytes())
        if mode == '1':
            (cfg / 'nds-script-calls.cfg').write_text('manual')
        out = root / 'generated'
        out.mkdir()
        # Old outputs should neither satisfy a request nor silently enable the adapter.
        (out / 'script_calls.h').write_text('/* stale header */')
        (out / 'script_calls.json').write_text('{"mode":"auto","admitted_roots":1}')
        calls, dsp = [], []
        opt = '--experimental-script-calls'

        def emit(command, **kwargs):
            if 'regen' in command:
                calls.append(command.copy())
            if 'dsp1' in command:
                dsp.append(command.copy())
            if '--region-report' in command:
                Path(command[command.index('--region-report') + 1]).write_text('{}')
            elif opt in command:
                if header is not None:
                    (out / 'script_calls.h').write_text(header)
                if mode == 'auto' and report is not None:
                    (out / 'script_calls.json').write_text(report)

        with patch.object(build_nds, 'ROOT', root), patch.object(build_nds.subprocess, 'run', emit), \
             patch.object(build_nds, 'native_blocks', return_value=({0x808000}, 1)), \
             patch.dict('os.environ', {'SMK_SCRIPT_CALLS': mode, 'SMK_GAME_HLE': game_hle}):
            build_nds.generate(root / 'upstream', out, 1, True, packed_ir=True, graph_race=True,
                               packed_speed=True, direct_routes=True, compact_regions=regions,
                               dsp1_native_commands=True, dsp1_hle=True)
        discovery, final = calls
        self.assertNotIn(opt, discovery)
        self.assertNotIn('-fipl-streams', discovery)
        for regen in calls:
            self.assertEqual(regen.count('--no-hle-hooks'), int(game_hle == '0'))
        self.assertEqual(len(dsp), 1)
        self.assertIn('--experimental-dsp1-hle', dsp[0])
        self.assertNotIn('--no-hle-hooks', dsp[0])
        return final, json.loads((out / 'ir-optimizations.json').read_text())

    def test_script_calls_only_affect_requested_final_emission(self):
        opt = '--experimental-script-calls'
        for mode in ('0', '1', 'auto'):
            for regions in (False, True):
                with self.subTest(mode=mode, regions=regions), TemporaryDirectory() as folder:
                    root = Path(folder)
                    out = root / 'generated'
                    final, policy = self._script_build(root, mode, regions=regions)
                    if mode == '0' or not regions:
                        self.assertNotIn(opt, final)
                        self.assertTrue({'script_calls', 'script_contract', 'script_discovery',
                                         'manual_rear_hle'}.isdisjoint(policy))
                        self.assertFalse((out / 'script_calls.h').exists())
                        self.assertFalse((out / 'script_calls.json').exists())
                        continue
                    self.assertEqual(final.count(opt), 1)
                    self.assertEqual(policy['script_calls'], build_nds.file_sha256(out / 'script_calls.h'))
                    self.assertIs(policy['manual_rear_hle'], False)
                    if mode == 'auto':
                        self.assertEqual(final[final.index(opt) + 1], 'auto')
                        self.assertNotIn('script_contract', policy)
                        self.assertEqual(policy['script_discovery'], build_nds.file_sha256(out / 'script_calls.json'))
                    else:
                        contract = root / 'recomp/nds-script-calls.cfg'
                        self.assertEqual(final[final.index(opt) + 1], contract)
                        self.assertNotIn('script_discovery', policy)
                        self.assertEqual(policy['script_contract'], build_nds.file_sha256(contract))

    def test_game_hooks_off_applies_before_discovery_and_keeps_device_translation(self):
        for mode in ('0', 'auto'):
            for regions in (False, True):
                with self.subTest(mode=mode, regions=regions), TemporaryDirectory() as folder:
                    root = Path(folder)
                    final, policy = self._script_build(root, mode, regions=regions, game_hle='0')
                    self.assertIs(policy['game_hle'], False)
                    self.assertIs(policy['manual_rear_hle'], False)
                    self.assertIs(policy['dsp1_hle'], True)
                    self.assertNotIn('script_contract', policy)
                    active = mode == 'auto' and regions
                    self.assertEqual('script_discovery' in policy, active)
                    self.assertEqual('--experimental-script-calls' in final, active)
                    if active:
                        self.assertEqual(final[final.index('--experimental-script-calls') + 1], 'auto')
                    # The compiler sees the same guest roots and original hook
                    # declarations, even for the separate reference sizing pass.
                    cfg = Path(final[final.index('--cfg-dir') + 1])
                    bank81 = (cfg / 'bank81.cfg').read_text()
                    self.assertIn('SmkSoundDelayWide', bank81)
                    self.assertEqual('SmkLayoutReady' in bank81, regions)
                    if regions:
                        bank80 = (cfg / 'bank80.cfg').read_text()
                        self.assertIn('func bank_80_BAE9 BAE9', bank80)
                        self.assertIn('func bank_80_BB7E BB7E', bank80)
                        self.assertIn('func bank_80_A2C4 A2C4 entry_mx:0,0', bank80)
                        self.assertIn('SmkWalkReady', bank80)

    def test_startup_upload_selection_controls_emission_and_link(self):
        for flag, request, mode in (('1', None, 'manual'), ('0', None, 'scalar'),
                                    ('1', 'scalar', 'scalar'), ('1', 'auto', 'auto'),
                                    ('0', 'auto', 'auto')):
            env = {'SMK_GAME_HLE': flag}
            if request is not None:
                env['SMK_STARTUP_UPLOAD'] = request
            with self.subTest(env=env), patch.dict('os.environ', env, clear=True), TemporaryDirectory() as folder:
                _, args = parse_scene_args([])
                self.assertEqual(args.startup_upload, mode)
                final, policy = self._script_build(Path(folder), 'auto', game_hle=flag)
                self.assertEqual(policy['startup_upload_mode'], mode)
                self.assertEqual(final.count('-fipl-streams'), int(mode == 'auto'))
                callback = {'StartupUpload.constprop.0'}
                no_callback = {'SmkSoundDelay', 'StartupUploadTest'}
                manual = mode == 'manual'
                self.assertIs(build_nds.check_linked_upload(mode, callback if manual else no_callback), manual)
                with self.assertRaisesRegex(ValueError, 'callback'):
                    build_nds.check_linked_upload(mode, no_callback if manual else callback)

        for flag, mode in (('0', 'manual'), ('1', 'unknown')):
            with patch.dict('os.environ', {'SMK_GAME_HLE': flag, 'SMK_STARTUP_UPLOAD': mode}), \
                    self.assertRaisesRegex(ValueError, 'startup upload'):
                parse_scene_args([])
        for mode in ('scalar', 'auto'):
            with patch.dict('os.environ', {'SMK_STARTUP_UPLOAD': mode}), patch('sys.stderr'):
                for opts in (['--external-rom'], ['--profile', 'baseline']):
                    with self.subTest(opts=opts, mode=mode), self.assertRaises(SystemExit):
                        parse_scene_args(opts)

    def test_packed_scene_uses_only_its_own_fit_plan(self):
        inherited = b'SMK_BANK_FAST_BUS=2\0SNESDS_RUNTIME_DEFS=\0SNESDS_ITCM_LIST=stale\0SNESDS_FIT_REPORT=stale\0'
        with TemporaryDirectory() as tmp, patch('subprocess.check_output', return_value=inherited):
            root = Path(tmp)
            asset = root/'ir.bin'
            asset.touch()
            env = build_nds.prepare_core(
                root, root/'gen', root/'work', stock=True, apu_mode='upload', resident_rom=False,
                hot_arm=1, fast_bus=2, shipping=True, block_trace='latest', itcm=True, tuning=False,
                projection=True, tile0_repeat=False, packed_asset=asset, bank_fast_bus=2,
                resident_ir=True, dual_screen=False)
            self.assertNotIn('SNESDS_ITCM_LIST', env)
            self.assertNotIn('SNESDS_FIT_REPORT', env)
            self.assertIn('-DSNESDS_LTO_ITCM=1', env['SNESDS_RUNTIME_DEFS'])

    def test_startup_upload_changes_only_port_callback(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            flags = set()
            for mode in ('manual', 'scalar', 'auto'):
                with patch.dict('os.environ', {'SMK_STARTUP_UPLOAD': mode}, clear=True), \
                        patch('subprocess.check_output', return_value=b'') as setup:
                    env = build_nds.prepare_core(
                        root, root/'gen', root/'work', stock=True, apu_mode='upload', resident_rom=False,
                        hot_arm=1, fast_bus=2, shipping=True, block_trace='latest', itcm=True, tuning=False,
                        projection=True, tile0_repeat=False, packed_asset=None, resident_ir=False, dual_screen=False)
                    self.assertEqual(setup.call_args.kwargs['env']['SNESDS_SPC_BATCHING'], 'upload')
                    flags.add((env['SNESDS_ARM7_CFLAGS'], env['SNESDS_CFLAGS']))
                    port = env['SNESDS_PORT_DEFS'].split()
                    self.assertIn('-DSNESRECOMP_BLOCK_TRACE_MODE=2', port)
                    self.assertEqual('-DSMK_DISABLE_STARTUP_HLE=1' in port, mode != 'manual')
            self.assertEqual(len(flags), 1)

    def test_game_hooks_off_rejects_manual_hook_contracts(self):
        with TemporaryDirectory() as folder, self.assertRaises(ValueError):
            self._script_build(Path(folder), '1', game_hle='0')

    def test_game_hook_audit_checks_all_widths_and_linked_irq(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / 'nds-race.hle'
            config.write_text('hle_func_if 8000 SmkDraw SmkDrawReady source\n')
            (root/'bank01.cfg').write_text('hle_func_if F00D SmkDelay SmkNarrow source\n')
            bank = root / 'bank01_v2.c'
            bank.write_text('RecompReturn bank_01_F00D_M1X1(CpuState *cpu) { return 0; }')
            check_no_game_hooks(config, root, '         w SmkRasterInterrupt\n02000000 T SmkSceneInvoke')
            for name in ('SmkRasterInterrupt', 'SmkDraw.constprop.0', 'SmkNarrow', 'SmkDelay'):
                with self.subTest(name=name), self.assertRaisesRegex(ValueError, 'linked game hook'):
                    check_no_game_hooks(config, root, '02000000 00000100 t ' + name)
            for generated in (bank, root/'script_calls.h', root/'entry.inc'):
                generated.write_text('if (SmkNarrow(cpu, _compiled_entry)) return 1;')
                with self.subTest(file=generated.name), self.assertRaisesRegex(ValueError, 'Unexpected game hook'):
                    check_no_game_hooks(config, root, '')
                generated.unlink()

    def test_script_emission_counts_generated_calls_separately_from_sites(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            self.assertIsNone(generation_evidence(root)['script_emission'])
            (root / 'script_calls.h').write_text('/* test */')
            (root / 'bank01_v2.c').write_text(
                'extern int sr_compact_script_call_1a(CpuState *, uint16, uint32);\n'
                'sr_compact_script_call_1a(cpu, _entry_s, 0x01aaaau);\n' * 2 +
                'return cpu_finish_hle_threaded_return(cpu, r, s, h);\n'
                'return cpu_finish_hle_return(cpu, r, s, h);\n')
            info = generation_evidence(root)['script_emission']
            self.assertIsNone(info['selected_sites'])
            self.assertEqual(info['direct_call_expressions'], 2)
            self.assertEqual(info['distinct_direct_pcs'], ['01AAAA'])
            self.assertEqual(info['threaded_hook_returns'], 1)
            self.assertEqual(info['ordinary_hook_returns'], 1)
            (root / 'script_calls.json').write_text('{"selected_sites":["01AAAA","018123"]}')
            self.assertEqual(generation_evidence(root)['script_emission']['selected_sites'],
                             ['01AAAA', '018123'])

    def test_script_discovery_preserves_platform_compile_flags(self):
        # Use the real target-specific make variables. A discovery report is
        # evidence for the manifest and must never select a different layout.
        runtime = ('src/core/cpu_state.c', 'src/core/paired_tail.c',
                   'src/core/common_cpu_infra.c', 'src/snes/dsp1_unit.cpp')
        generated = ('gen/bank80_v2.c', 'gen/compact_v2.c', 'gen/dsp1_program.c')
        with TemporaryDirectory() as folder:
            root = Path(folder)
            for name in (*generated, *('runtime/' + source for source in runtime),
                         'gen/script_calls.h', 'port/hle/race.c', 'snesds/include/snesds_runtime_config.h'):
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.touch()
            (root / 'snesds/runtime-sources.txt').write_text('\n'.join(runtime[:-1]) + '\n')
            (root / 'snesds/runtime-dsp1-sources.txt').write_text(runtime[-1] + '\n')

            def commands(mode, hot, game_hle='1'):
                output = subprocess.check_output([
                    'make', '-n', '-f', build_nds.ROOT / 'port/core.mk', 'all',
                    'CC=dry-c', 'CXX=dry-cxx', 'SNESDS_ROOT=snesds', 'SNESDS_RUNTIME=runtime',
                    'SMK_STOCK_SIZE=1', 'SMK_SHIPPING=1', 'SMK_BANK_FAST_BUS=2', 'SMK_FAST_BUS=2',
                    'SMK_DIRECT_PROJECTION=1', 'SMK_SCRIPT_CALLS=' + mode,
                    'SMK_HOT_ARM=' + hot, 'SMK_DSP_HOT_ARM=' + hot, 'SMK_GAME_HLE=' + game_hle,
                    'SNESDS_RUNTIME_DEFS=-DSNESDS_ITCM_EXECUTOR=1 -DSNESDS_LTO_ITCM=1',
                ], cwd=root, text=True)
                return {line.split()[-1]: line for line in output.splitlines() if line.startswith('dry-')}

            # Compare the same sources under both the stock mixed policy and
            # the uniform Thumb file flags. Neither is chosen by discovery.
            configured = {hot: commands('1', hot) for hot in ('0', '1')}
            (root / 'gen/script_calls.json').write_text('{"mode":"auto","admitted_roots":1}')
            expected = {'build/core/' + str(Path(f).with_suffix('.o'))
                        for f in (*generated, *('rt/' + source for source in runtime), 'race.c')}
            for hot, manual in configured.items():
                automatic = commands('auto', hot)
                self.assertEqual(set(manual), expected)
                self.assertEqual(set(automatic), expected)
                # Without the C list walker, compact_v2.c must own the adapter.
                # Preserve the runtime placement flags even without race.o.
                hookless = commands('auto', hot, game_hle='0')
                self.assertEqual(set(hookless), expected - {'build/core/race.o'})
                self.assertNotIn('-DSNESRECOMP_SCRIPT_OWNER_EXTERNAL=1', hookless['build/core/gen/compact_v2.o'])
                for unit in ('core/cpu_state.o', 'snes/dsp1_unit.o'):
                    self.assertIn('-DSNESRECOMP_HOT_SCRIPT_CALLS=1', hookless['build/core/rt/src/' + unit])
                self.assertIn('-DSMK_SCRIPT_CALLS=1', manual['build/core/race.o'])
                self.assertIn('-DSNESRECOMP_SCRIPT_OWNER_EXTERNAL=1', manual['build/core/gen/compact_v2.o'])
                for obj in sorted(expected):
                    with self.subTest(hot=hot, obj=obj):
                        self.assertEqual(automatic[obj], manual[obj])
                        arm = hot == '1' and ('/rt/' in obj or obj.endswith('/dsp1_program.o'))
                        flags = manual[obj].split()
                        self.assertEqual([f for f in flags if f in ('-mthumb', '-marm')],
                                         ['-marm' if arm else '-mthumb'])
                        self.assertEqual([f for f in flags if f.startswith('-O')][-1],
                                         '-O2' if arm else '-Oz')

    def test_script_calls_reject_missing_or_invalid_evidence(self):
        for mode in ('1', 'auto'):
            for header in (None, '  '):
                with self.subTest(mode=mode, header=header), TemporaryDirectory() as folder:
                    with self.assertRaisesRegex(ValueError, 'omitted'):
                        self._script_build(Path(folder), mode, header=header)
        for report in (None, 'not JSON', '[]', '{"mode":"manual","admitted_roots":3}', '{"mode":"auto"}',
                       '{"mode":"auto","admitted_roots":0}', '{"mode":"auto","admitted_roots":true}',
                       '{"mode":"auto","admitted_roots":"2"}'):
            with self.subTest(report=report), TemporaryDirectory() as folder:
                root = Path(folder)
                with self.assertRaises(ValueError):
                    self._script_build(root, 'auto', report=report)
                self.assertFalse((root / 'generated/ir-optimizations.json').exists())
        with TemporaryDirectory() as folder, self.assertRaisesRegex(ValueError, 'SMK_SCRIPT_CALLS'):
            self._script_build(Path(folder), 'unknown')

    def test_unpaired_final_emission_preserves_graph_and_dispatch(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            (root/'recomp').mkdir()
            hooks = (build_nds.ROOT/'recomp/nds-race.hle').read_text()
            (root/'recomp/nds-race.hle').write_text(hooks)
            (root/'smk.sfc').write_bytes(bytes(65536))
            calls = []

            def run(command, **kwargs):
                if 'regen' in command:
                    calls.append(command.copy())
                if '--region-report' in command:
                    Path(command[command.index('--region-report')+1]).write_text('{}')

            with patch.object(build_nds, 'ROOT', root), patch.object(build_nds.subprocess, 'run', run), \
                 patch.object(build_nds, 'native_blocks', return_value=({0x808000}, 1)):
                build_nds.generate(root/'upstream', root/'generated', 1, True,
                                   packed_ir=True, graph_race=True, packed_speed=True,
                                   packed_pairs=False, native_short_runs=True, tuned_ir=True,
                                   packed_layout="both", packed_fast_count=142, packed_secondary_calls=True,
                                   packed_secondary_split=86, direct_routes=True, native_select=True,
                                   decision_graphs=48, wram_regions='loops', compact_regions=True)
            discovery, final = calls
            self.assertTrue(set(build_nds.REGION_FLAGS).isdisjoint(discovery))
            count = len(build_nds.REGION_FLAGS)
            self.assertEqual(tuple(final[-count:]), build_nds.REGION_FLAGS)
            final = final[:-count]
            self.assertIn('--experimental-packed-pairs', discovery)
            self.assertNotIn('--experimental-packed-pairs', final)
            self.assertEqual([arg for arg in discovery[:discovery.index('--region-report')]
                              if arg != '--experimental-packed-pairs'], final[:-8])
            self.assertEqual(final[-8], '--experimental-packed-fast-count=142')
            self.assertEqual(final[-7], '--experimental-direct-routes')
            self.assertEqual(final[-6], '--experimental-native-select')
            self.assertEqual(final[-5], '--experimental-decision-graphs=48')
            self.assertEqual(final[-4], '--experimental-wram-regions=loops')
            self.assertEqual(final[-3], '--experimental-packed-secondary-calls')
            self.assertEqual(final[-2], '--experimental-packed-secondary-split=86')
            self.assertEqual(final[-1], '--experimental-packed-layout=both')
            self.assertIn('--experimental-inline-packed-dispatch', final)
            policy = json.loads((root/'generated/ir-optimizations.json').read_text())
            self.assertEqual(policy['packed_fast_count'], 142)
            self.assertEqual(policy['locality'], list(build_nds.REGION_FLAGS))
            self.assertIn(hooks, (root/'generated-cfg/bank80.cfg').read_text())
            self.assertFalse((root/'recomp/bank80.cfg').exists())
            self.assertTrue(policy['direct_routes'])
            self.assertTrue(policy['native_select'])
            self.assertEqual(policy['decision_graphs'], 48)
            self.assertEqual(policy['wram_regions'], 'loops')
            self.assertTrue(policy['packed_secondary_calls'])
            self.assertEqual(policy['packed_secondary_split'], 86)
            self.assertEqual(policy['packed_layout'], 'both')
            self.assertIs(policy['packed_pairs'], False)
            self.assertIs(policy['graph_packed_pairs'], True)

    def test_go_page_index_offsets_and_local_calls(self):
        bank = 'bank80_v2.c'
        prefix = ('// π\n#include "snesrecomp/game/generated_support.h"\n'
                  '#include "compact_v2.h"\n').encode()
        body = (b'RecompReturn race(CpuState *cpu) {\n'
                b'    /* race(cpu) */ return race(cpu);\n}')
        other = b'RecompReturn keep(CpuState *cpu) {\n    return race(cpu);\n}'
        data = prefix + body + b'\n' + other + b'\n'
        rows = [dict(name=name, file=bank, start=data.index(value), end=data.index(value)+len(value))
                for name, value in [('race', body), ('keep', other)]]
        with TemporaryDirectory() as folder, patch('subprocess.check_output', return_value=json.dumps(rows)):
            root = Path(folder)
            (root/bank).write_bytes(data)
            original, definitions = index_banks(root, root)
            manifest = partition_files([('title', ['race'])], original, definitions, root, root)
            self.assertEqual(manifest[0]['entries'], ['SnesDs_CodeBody_race'])
            resident = (root/bank).read_bytes()
            self.assertIn(b'SmkSceneInvoke(cpu, 0u, 0u)', resident)
            self.assertIn(other, resident)
            cold = (root/'scene_0_0.c').read_bytes()
            self.assertTrue(cold.startswith(prefix))
            self.assertNotIn(other, cold)
            self.assertIn(b'/* race(cpu) */ return SnesDs_CodeBody_race(cpu)', cold)

    def test_secondary_table_placement(self):
        syms = {'__itcm_start': (100, 0, 'A'), '__itcm_end': (300, 0, 'A'),
                '__dtcm_data_start': (600, 0, 'A'), '__dtcm_data_top': (1000, 0, 'A'),
                'sr_compact_run': (100, 120, 'T'), 'sr_compact_wide_144': (420, 80, 't'),
                'sr_secondary_low': (640, 344, 'd'), 'sr_secondary_high': (220, 80, 't')}
        validate_executor_placement(syms, True, True)
        for name, address in [('sr_secondary_low', 657), ('sr_secondary_high', 221)]:
            wrong = dict(syms)
            wrong[name] = (address, *syms[name][1:])
            with self.assertRaisesRegex(ValueError, 'placement'):
                validate_executor_placement(wrong, True, True)
            del wrong[name]
            with self.assertRaisesRegex(ValueError, 'placement'):
                validate_executor_placement(wrong, True, True)

    def test_primary_and_secondary_placement(self):
        syms = {'__itcm_start': (100, 0, 'A'), '__itcm_end': (300, 0, 'A'),
                'sr_compact_run': (100, 200, 'T'), 'sr_compact_wide.lto_priv.0': (400, 64, 't')}
        validate_executor_placement(syms)
        with self.assertRaisesRegex(ValueError, 'placement'):
            validate_executor_placement(syms, secondary_calls=True)
        leaves = dict(syms)
        del leaves['sr_compact_wide.lto_priv.0']
        leaves['sr_compact_wide_144.lto_priv.0'] = (400, 32, 't')
        leaves['sr_compact_wide_256'] = (500, 64, 'T')
        validate_executor_placement(leaves, secondary_calls=True)
        leaves['sr_compact_wide_256'] = (299, 64, 'T')
        with self.assertRaisesRegex(ValueError, 'placement'):
            validate_executor_placement(leaves, secondary_calls=True)
        for symbol, address in [('sr_compact_run', 101), ('sr_compact_wide.lto_priv.0', 100),
                                ('sr_compact_wide.lto_priv.0', 290)]:
            bad = dict(syms)
            bad[symbol] = (address, *syms[symbol][1:])
            with self.assertRaisesRegex(ValueError, 'placement'):
                validate_executor_placement(bad)
            del bad[symbol]
            with self.assertRaisesRegex(ValueError, 'placement'):
                validate_executor_placement(bad)

    def test_manual_hardware_trace_preserves_other_flags(self):
        flags = hardware_trace_flags('-DOTHER=1').split()
        self.assertNotIn('-DSNESDS_HW_TRACE_SAMPLE=1', flags)
        sampled = hardware_trace_flags('-DOTHER=1', sample_arm9=True).split()
        self.assertEqual(sampled, flags + ['-DSNESDS_HW_TRACE_SAMPLE=1'])
        for flag in ('-DOTHER=1', '-DSNESDS_HW_TRACE=1', '-DSNESDS_HW_TRACE_BOOT_FRAME=0',
                     '-DSNESDS_HW_TRACE_SYNC=1', '-DSNESDS_HW_TRACE_NO_PC=1'):
            self.assertIn(flag, flags)

    def test_scene_driver_carries_game_hook_policy_to_build_and_link(self):
        for flag in ('0', '1'):
            with patch.dict('os.environ', {'SMK_GAME_HLE': flag, 'SMK_SCRIPT_CALLS': 'auto'}):
                _, args = parse_scene_args([])
                self.assertIs(args.game_hle, flag == '1')
        with patch.dict('os.environ', {'SMK_GAME_HLE': '0', 'SMK_SCRIPT_CALLS': '0'}):
            for opts in (['--external-rom'], ['--check-race-hle'], ['--profile', 'baseline']):
                with self.subTest(opts=opts), patch('sys.stderr'), self.assertRaises(SystemExit):
                    parse_scene_args(opts)

    def test_external_rom_uses_same_stock_profile_and_no_diagnostics(self):
        _, debug = parse_scene_args([])
        _, release = parse_scene_args(['--external-rom'])
        self.assertFalse(debug.external_rom)
        self.assertNotEqual(debug.output, release.output)
        self.assertEqual(vars(release), dict(vars(debug), output=release.output, external_rom=True))
        for opts in (['--replay', 'race.rec'], ['--sample-arm9'], ['--hardware-trace'], ['--executor-probe']):
            with self.subTest(opts=opts), patch('sys.stderr'), self.assertRaises(SystemExit):
                parse_scene_args(['--external-rom', *opts])

    def test_stock_preset_and_explicit_comparisons(self):
        args = Namespace(profile=None, generated=None, native_hotpaths=None, race_budget=None,
                         dsp_hot_arm=None, hirom_fast=None, bank_fast_bus=None)
        resolve_scene_profile(args)
        self.assertEqual((args.profile, args.race_budget, args.bank_fast_bus), ('stock', 4000, 2))
        self.assertTrue(args.tuned_ir and args.projection_ir and args.native_hotpaths and args.hirom_fast)
        args.dsp_hot_arm, args.bank_fast_bus, args.native_hotpaths = False, 1, False
        resolve_scene_profile(args)
        self.assertEqual((args.dsp_hot_arm, args.bank_fast_bus, args.native_hotpaths), (False, 1, False))

    def test_guest_level_only_extends_fresh_stock_generation(self):
        _, stock = parse_scene_args([])
        self.assertEqual(stock.guest_level, 'O2')
        self.assertTrue(stock.fit and stock.drop_unreached)
        _, legacy = parse_scene_args(['--legacy-guest'])
        self.assertIsNone(legacy.guest_level)
        self.assertFalse(legacy.fit or legacy.drop_unreached)
        for switch in ('fit', 'drop_unreached'):
            option = switch.replace('_', '-')
            _, comparison = parse_scene_args(['--no-' + option])
            self.assertEqual(vars(comparison), dict(vars(stock), **{switch: False}))
            with patch('sys.stderr'), self.assertRaises(SystemExit):
                parse_scene_args(['--legacy-guest', '--' + option])
        for level in ('O2', 'O3'):
            _, requested = parse_scene_args(['-' + level])
            self.assertEqual(vars(requested), dict(vars(stock), guest_level=level))
            self.assertFalse(can_reuse_reference(requested))
        for options in (['-O0'], ['-O2', '-O3'], ['-O2', '--generated', 'old'],
                        ['-O3', '--profile', 'restored'], ['-O2', '--profile', 'baseline'],
                        ['-O3', '--profile', 'compact-ir'],
                        ['-O2', '--profile', 'benchmark', '--replay', 'race.rec']):
            with self.subTest(options=options), patch('sys.stderr'), self.assertRaises(SystemExit):
                parse_scene_args(options)

    def test_guest_level_preserves_discovery_and_stock_flags(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            (root/'recomp').mkdir()
            (root/'recomp/nds-race.hle').write_text('# test\n')
            (root/'smk.sfc').write_bytes(bytes(65536))
            output = root/'generated'
            commands = []

            def run(command, **kwargs):
                commands.append(command.copy())
                if '--region-report' in command:
                    Path(command[command.index('--region-report')+1]).write_text('{}')

            for level in (None, 'O2', 'O3'):
                commands.clear()
                with patch.object(build_nds, 'ROOT', root), patch.object(build_nds.subprocess, 'run', run), \
                     patch.object(build_nds, 'native_blocks', return_value=({0x808000}, 1)), \
                     patch('build_scene_nds.run'):
                    generate_race(root/'upstream', output, 4000, 1, tuned_ir=True, projection_ir=True,
                                  native_hotpaths=True, compact_nz=True, compact_alu='packed',
                                  packed_pairs=False, packed_layout='both', direct_routes=True,
                                  compact_regions=True, dsp1_hle=True, guest_level=level,
                                  drop_unreached=bool(level), fit=bool(level))
                policy = json.loads((output/'ir-optimizations.json').read_text())
                if level is None:
                    self.assertNotIn('guest_level', policy)
                    control = commands.copy()
                    self.assertIn('--region-report', control[1])
                    self.assertIn('regen', control[2])
                    self.assertTrue(set(build_nds.REGION_FLAGS).issubset(control[2]))
                    self.assertIn('dsp1', control[3])
                else:
                    self.assertEqual(policy['guest_level'], level)
                    self.assertTrue(policy['drop_unreached'] and policy['fit'])
                    expected = ['-' + level, '-fdrop-unreached', '--host-source', root/'port/hle',
                                '--program-report', output/'program-report.json']
                    self.assertEqual(commands, [control[0], control[1], control[2] + expected, control[3]])

    def test_fit_uses_real_trial_image_and_matching_map(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            (root/'program-report.json').write_text('{}')
            header = root/'fit.h'
            header.write_text('#define SNESDS_COLD_sr_compact_run ~,\n')
            plan = dict(fast_memory=dict(bytes=32512, capacity=32768))
            with patch('build_scene_nds.subprocess.check_output', return_value=json.dumps(plan)) as invoke:
                result = plan_itcm(root, root, root, header)
            self.assertEqual(result['header_sha256'], build_nds.file_sha256(header))
            cmd = invoke.call_args[0][0]
            self.assertEqual(cmd[cmd.index('--map')+1], root/'work/build/game/game.map')
            for arg in ('--lib', '--elf'):
                self.assertEqual(cmd[cmd.index(arg)+1], root/'work/build/game/game.elf')
            self.assertEqual(cmd[cmd.index('--cold-header')+1], header)
            self.assertEqual(cmd[cmd.index('--report')+1], root/'program-report.json')
            plan['fast_memory']['bytes'] = 32769
            with patch('build_scene_nds.subprocess.check_output', return_value=json.dumps(plan)), \
                 self.assertRaisesRegex(ValueError, 'ITCM'):
                plan_itcm(root, root, root, header)
        with patch.dict('os.environ', SNESDS_LDFLAGS='-Wl,--gc-sections'):
            self.assertIn('--noinhibit-exec', trial_environment()['SNESDS_LDFLAGS'])
            self.assertEqual(build_nds.os.environ['SNESDS_LDFLAGS'], '-Wl,--gc-sections')

    def test_guest_level_requires_matching_compiler_manifest(self):
        with TemporaryDirectory() as folder:
            tree = Path(folder)
            path = tree/'optimization-manifest.json'
            check_guest_level(tree, {}, None)
            requested = {'guest_level': 'O2'}
            with self.assertRaisesRegex(ValueError, 'Missing optimization-manifest'):
                check_guest_level(tree, requested, 'O2')
            names = ('promote-state', 'packed-runs', 'packed-flow', 'packed-families', 'direct-routes',
                     'region-state', 'graph-state', 'region-memory', 'region-profit',
                     'share-region-bodies', 'share-call-exits')
            manifest = dict(level='O2', compact_code=True, profile='shipping',
                            passes=[dict(name=n, enabled=True, static_count=0) for n in names])
            path.write_text(json.dumps(manifest))
            check_guest_level(tree, requested, 'O2')
            for recorded, level in (({}, None), (requested, None), ({}, 'O2'), (dict(guest_level='O3'), 'O3')):
                with self.subTest(recorded=recorded, level=level), self.assertRaisesRegex(ValueError, 'level'):
                    check_guest_level(tree, recorded, level)
            for change in (dict(compact_code=False), dict(profile='diagnostic')):
                path.write_text(json.dumps(dict(manifest, **change)))
                with self.assertRaisesRegex(ValueError, 'compact shipping'):
                    check_guest_level(tree, requested, 'O2')
            for name in ('promote-state', 'region-profit', 'share-region-bodies', 'share-call-exits'):
                for replacement in ([], [dict(name=name, enabled=False)]):
                    passes = [r for r in manifest['passes'] if r['name'] != name] + replacement
                    path.write_text(json.dumps(dict(manifest, passes=passes)))
                    with self.subTest(name=name, replacement=replacement), self.assertRaisesRegex(ValueError, name):
                        check_guest_level(tree, requested, 'O2')
            requested['drop_unreached'] = True
            path.write_text(json.dumps(manifest))
            with self.assertRaisesRegex(ValueError, 'drop-unreached'):
                check_guest_level(tree, requested, 'O2')
            manifest['passes'].append(dict(name='drop-unreached', enabled=True))
            manifest['level'] = requested['guest_level'] = 'O3'
            path.write_text(json.dumps(manifest))
            with self.assertRaisesRegex(ValueError, 'algorithm-fill'):
                check_guest_level(tree, requested, 'O3')
            manifest['passes'].extend(dict(name=n, enabled=True) for n in ('algorithm-loops', 'algorithm-fill'))
            path.write_text(json.dumps(manifest))
            check_guest_level(tree, requested, 'O3')

    def test_benchmark_is_the_measured_replay_policy(self):
        common = ['--output', 'out', '--replay', 'race.rec']
        _, explicit = parse_scene_args(common + [
            '--profile', 'restored', '--compact-nz', '--compact-alu', 'packed',
            '--experimental-dtcm-stack', '--no-packed-pairs', '--experimental-packed-layout', 'both',
            '--experimental-itcm-executor', '--experimental-secondary-calls', 'tcm',
            '--experimental-hdma-plan', '--experimental-direct-routes', '--experimental-raster-spans',
            '--experimental-decision-graphs', '48', '--experimental-wram-regions', 'loops',
            '--experimental-native-select', '--experimental-code-placement', 'clusters'])
        _, preset = parse_scene_args(common + ['--profile', 'benchmark'])
        self.assertEqual(vars(preset), dict(vars(explicit), profile='benchmark'))
        self.assertEqual((ITCM_HANDLER_COUNT, DTCM_SECONDARY_COUNT), (130, 86))
        self.assertEqual(preset.race_budget, 8000)
        self.assertFalse(preset.hardware_trace or preset.sample_arm9 or preset.file_order_title)

    def test_small_budgets_require_a_separate_generation(self):
        common = ['--output', 'out', '--replay', 'race.rec']
        for budget in ('0', '4000'):
            _, trial = parse_scene_args(common + ['--profile', 'benchmark', '--race-budget', budget])
            self.assertEqual(trial.race_budget, int(budget))
            self.assertFalse(can_reuse_reference(trial))
            with patch('sys.stderr'), self.assertRaises(SystemExit):
                parse_scene_args(common + ['--profile', 'restored', '--race-budget', budget])
        with patch('sys.stderr'), self.assertRaises(SystemExit):
            parse_scene_args(common + ['--profile', 'benchmark', '--race-budget', '-1'])

    def test_benchmark_requires_replay_and_leaves_playable_defaults_alone(self):
        with patch('sys.stderr'), self.assertRaises(SystemExit) as error:
            parse_scene_args(['--profile', 'benchmark', '--output', 'out'])
        self.assertEqual(error.exception.code, 2)
        _, normal = parse_scene_args([])
        _, replay = parse_scene_args(['--replay', 'race.rec'])
        self.assertNotEqual(normal.output, replay.output)
        self.assertEqual(vars(replay), dict(vars(normal), output=replay.output, replay=Path('race.rec')))
        self.assertEqual(normal.profile, 'stock')
        self.assertFalse(normal.experimental_dtcm_stack or normal.hardware_trace or normal.sample_arm9)
        self.assertTrue(normal.experimental_itcm_executor and normal.experimental_native_select
                        and normal.experimental_hdma_plan and normal.experimental_raster_spans
                        and normal.experimental_direct_routes and normal.no_packed_pairs
                        and normal.experimental_dsp1_hle and normal.experimental_phase_liveness)
        self.assertEqual(normal.experimental_decision_graphs, 48)
        self.assertEqual(normal.experimental_wram_regions, 'loops')
        self.assertEqual(normal.experimental_code_placement, 'clusters')
        self.assertEqual(normal.experimental_runtime_layout, 'rom-index')
        self.assertEqual(normal.compact_alu, 'packed')
        self.assertEqual(normal.video_mode, 'indexed')
        self.assertEqual(normal.experimental_extra_phase_limit, 512)
        self.assertFalse(can_reuse_reference(normal))

    def test_race_lcd_preserves_the_stock_core(self):
        _, stock = parse_scene_args([])
        self.assertEqual(stock.race_lcd, 'single')
        with TemporaryDirectory() as tmp, patch('subprocess.check_output', return_value=b'SMK_BANK_FAST_BUS=2\0SNESDS_RUNTIME_DEFS=\0'):
            root = Path(tmp)
            (root/'ir.bin').touch()
            for mode in ('single', 'vram', 'dual', 'crop'):
                _, args = parse_scene_args(['--race-lcd', mode])
                layout = 'rom-rrip' if mode == 'dual' else 'rom-index'
                self.assertEqual(vars(args), dict(vars(stock), race_lcd=mode, experimental_runtime_layout=layout))
                env = build_nds.prepare_core(
                    root, root/'gen', root/'work', stock=True, apu_mode='upload', resident_rom=False,
                    hot_arm=1, fast_bus=2, shipping=True, block_trace='latest', itcm=True, tuning=False,
                    projection=True, tile0_repeat=True, packed_asset=root/'ir.bin', resident_ir=True, bank_fast_bus=2,
                    dual_screen=False, hdma_plan=True, raster_spans=True, video_mode='indexed', race_lcd=mode)
                flags = env['SNESDS_CFLAGS'].split()
                self.assertEqual('-DSNESDS_ARM7_PCM_BANK_D=1' in flags, mode != 'single')
                self.assertEqual('-DSNESDS_VIDEO_SPLIT_LCD=1' in flags, mode in ('dual', 'crop'))
                self.assertEqual('-DSMK_CROP_LCD=1' in flags, mode == 'crop')
                self.assertEqual('-DSNESDS_STATS=0' in flags, mode == 'crop')
                self.assertNotIn('-DSNESDS_VIDEO_DUAL_SCREEN=1', flags)
                for flag in ('VIDEO_M7_TILE0', 'SCANOUT_SPANS', 'ARM7_LOCAL_IRQ', 'VIDEO_SPARSE_UPDATES'):
                    self.assertIn('-DSNESDS_' + flag + '=1', flags)
                self.assertIn('-DSNESDS_ARM7_INPUT_LINE=224', env['SNESDS_ARM7_CFLAGS'])
                self.assertIn('-DSNESDS_ARM7_IPL_HANDSHAKE=2', env['SNESDS_ARM7_CFLAGS'])
        for bad in (['--no-tile0-repeat'], ['--video-mode', 'standard'], ['--profile', 'baseline']):
            with patch('sys.stderr'), self.assertRaises(SystemExit):
                parse_scene_args(['--race-lcd', 'dual', *bad])

    def test_video_presets_only_change_shared_renderer_options(self):
        _, stock = parse_scene_args([])
        for mode in ('standard', 'indexed', 'sparse', 'affine'):
            _, control = parse_scene_args(['--video-mode', mode])
            self.assertEqual(vars(control), dict(vars(stock), video_mode=mode,
                                                 tile0_repeat=mode == 'indexed'))
        self.assertTrue(stock.tile0_repeat)
        _, off = parse_scene_args(['--no-tile0-repeat'])
        self.assertEqual(vars(off), dict(vars(stock), tile0_repeat=False))
        for mode in ('sparse', 'affine'):
            with patch('sys.stderr'), self.assertRaises(SystemExit):
                parse_scene_args(['--video-mode', mode, '--tile0-repeat'])
        self.assertEqual(build_nds.video_flags('standard'), '')
        self.assertEqual(build_nds.video_flags('indexed').split(),
                         ['-DSNESDS_RASTER_ROW_INDEX=1', '-DSNESDS_VIDEO_M7_VRAM_G=1',
                          '-DSNESDS_VIDEO_SPARSE_UPDATES=1'])
        sparse = build_nds.video_flags('sparse').split()
        self.assertIn('-DSNESDS_VIDEO_SPARSE_UPDATES=1', sparse)
        affine = build_nds.video_flags('affine').split()
        self.assertEqual(affine[:len(sparse)], sparse)
        for flag in ('VRAM_G', 'SPLIT_ADD', 'AUTO_STEP', 'STEP_DMA'):
            self.assertIn('-DSNESDS_VIDEO_M7_' + flag + '=1', affine)
        with patch('sys.stderr'), self.assertRaises(SystemExit):
            parse_scene_args(['--profile', 'restored', '--video-mode', 'affine'])

    def test_benchmark_comparisons_preserve_unrelated_options(self):
        common = ['--output', 'out', '--profile', 'benchmark', '--replay', 'race.rec']
        _, baseline = parse_scene_args(common)
        _, wide = parse_scene_args(common + ['--experimental-decision-graphs', '144'])
        self.assertEqual(vars(wide), dict(vars(baseline), experimental_decision_graphs=144))
        for opts in (['--experimental-decision-graphs', '0'], ['--thumb-size-executor'],
                     ['--file-order-title'], ['--executor-probe']):
            with self.subTest(options=opts), patch('sys.stderr'), self.assertRaises(SystemExit):
                parse_scene_args(common + opts)

    def test_runtime_and_firmware_experiments_are_opt_in(self):
        common = ['--output', 'out', '--profile', 'benchmark', '--replay', 'race.rec']
        _, baseline = parse_scene_args(common)
        self.assertIsNone(baseline.experimental_runtime_layout)
        self.assertEqual(baseline.experimental_extra_phase_limit, 0)
        self.assertFalse(baseline.experimental_phase_liveness)
        self.assertFalse(baseline.experimental_dsp1_hle)
        _, hle = parse_scene_args(common + ['--experimental-dsp1-hle'])
        self.assertEqual(vars(hle), dict(vars(baseline), experimental_dsp1_hle=True))
        self.assertFalse(baseline.experimental_projection_math)
        _, math = parse_scene_args(common + ['--experimental-projection-math'])
        self.assertEqual(vars(math), dict(vars(baseline), experimental_projection_math=True))
        _, live = parse_scene_args(common + ['--experimental-phase-liveness'])
        self.assertEqual(vars(live), dict(vars(baseline), experimental_phase_liveness=True))
        _, fast = parse_scene_args(common + ['--experimental-runtime-layout', 'transfers',
                                             '--experimental-extra-phase-limit', '512'])
        self.assertEqual(vars(fast), dict(vars(baseline), experimental_runtime_layout='transfers',
                                          experimental_extra_phase_limit=512))
        self.assertEqual(build_nds.runtime_layout_flags(None), '')
        flags = build_nds.runtime_layout_flags('compact').split()
        self.assertEqual(flags, ['-DSNESRECOMP_FAST_WRAM_CALLS=1', '-DSNESDS_SPLIT_ROM_HITS=1'])
        self.assertEqual(build_nds.runtime_layout_flags('transfers').split(),
                         flags + ['-DSNESDS_ITCM_TRANSFERS=1'])
        for opts in (['--experimental-extra-phase-limit', '-1'],
                     ['--experimental-phase-liveness', '--generated', 'old'],
                     ['--experimental-dsp1-hle', '--generated', 'old'],
                     ['--experimental-projection-math', '--generated', 'old'],
                     ['--experimental-extra-phase-limit', '513'],
                     ['--experimental-extra-phase-limit', '16', '--generated', 'old'],
                     ['--profile', 'restored', '--experimental-runtime-layout', 'compact']):
            with self.subTest(opts=opts), patch('sys.stderr'), self.assertRaises(SystemExit):
                parse_scene_args(common + opts)

    def test_page_index_keeps_transfer_placement_and_dsp_options(self):
        args = ['--output', 'out', '--profile', 'benchmark', '--replay', 'race.rec',
                '--experimental-extra-phase-limit', '512', '--experimental-phase-liveness']
        _, base = parse_scene_args(args + ['--experimental-runtime-layout', 'transfers'])
        _, dual_lru = parse_scene_args(['--race-lcd', 'dual', '--experimental-runtime-layout', 'rom-index'])
        self.assertEqual(dual_lru.experimental_runtime_layout, 'rom-index')
        self.assertEqual(build_nds.runtime_layout_flags('rom-rrip').split(),
                         build_nds.runtime_layout_flags('rom-index').split() + ['-DSNESDS_ROM_RRIP=1'])
        _, indexed = parse_scene_args(args + ['--experimental-runtime-layout', 'rom-index'])
        self.assertEqual(vars(indexed), dict(vars(base), experimental_runtime_layout='rom-index'))
        self.assertEqual(build_nds.runtime_layout_flags('rom-index').split(),
                         build_nds.runtime_layout_flags('transfers').split() +
                         ['-DSNESDS_DTCM_ROM_INDEX=128', '-DSNESRECOMP_COLD_BLOCK_HISTORY=1'])

    def test_sizing_build_cannot_hide_requested_dsp_generation(self):
        common = ['--profile', 'baseline', '--output', 'out', '--race-budget', '5750']
        _, base = parse_scene_args(common)
        self.assertTrue(can_reuse_reference(base))
        for flags in (['--experimental-dsp1-hle'], ['--experimental-phase-liveness'], ['--experimental-projection-math'],
                      ['--experimental-extra-phase-limit', '512']):
            with self.subTest(flags=flags):
                _, trial = parse_scene_args(common + flags)
                self.assertFalse(can_reuse_reference(trial))

    def test_dsp_phase_limit_reaches_only_firmware_generation(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            for limit in (0, 512):
                output = root/str(limit)
                with patch.object(build_nds, 'ROOT', root), patch.object(build_nds.subprocess, 'run') as run:
                    build_nds.generate(root/'upstream', output, 1, False,
                                       dsp1_native_commands=True, extra_phase_limit=limit)
                commands = [c.args[0] for c in run.call_args_list]
                phases = [c for c in commands if '--experimental-extra-phase-limit' in c]
                self.assertEqual(len(phases), int(bool(limit)))
                if limit:
                    self.assertIn('dsp1', phases[0])
                    self.assertEqual(phases[0][-2:], ['--experimental-extra-phase-limit', '512'])
                policy = json.loads((output/'ir-optimizations.json').read_text())
                self.assertEqual(policy.get('extra_phase_limit', 0), limit)
            with self.assertRaises(ValueError):
                build_nds.generate(root/'upstream', root/'invalid', 1, False, extra_phase_limit=512)

    def test_dsp_liveness_preserves_other_generation_options(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            for enabled in (False, True):
                output = root / str(enabled)
                with patch.object(build_nds, 'ROOT', root), patch.object(build_nds.subprocess, 'run') as run:
                    build_nds.generate(root/'upstream', output, 1, False, dsp1_native_commands=True,
                                       extra_phase_limit=512, phase_liveness=enabled)
                commands = [c.args[0] for c in run.call_args_list]
                dsp, = [c for c in commands if 'dsp1' in c]
                flag = '--experimental-phase-liveness'
                self.assertEqual([c for c in commands if flag in c], [dsp] if enabled else [])
                self.assertEqual(dsp[-2:], ['--experimental-extra-phase-limit', '512'])
                passes = json.loads((output/'ir-optimizations.json').read_text())
                self.assertEqual('phase_liveness' in passes, enabled)
                self.assertEqual(passes.get('phase_liveness', False), enabled)
            with self.assertRaises(ValueError):
                build_nds.generate(root/'upstream', root/'invalid', 1, False, phase_liveness=True)

    def test_command_hle_reaches_only_dsp_generation(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            for enabled in (False, True):
                output = root / str(enabled)
                with patch.object(build_nds, 'ROOT', root), patch.object(build_nds.subprocess, 'run') as run:
                    build_nds.generate(root/'upstream', output, 1, False, dsp1_native_commands=True,
                                       phase_liveness=True, extra_phase_limit=512, dsp1_hle=enabled)
                commands = [c.args[0] for c in run.call_args_list]
                dsp, = [c for c in commands if 'dsp1' in c]
                self.assertEqual([c for c in commands if '--experimental-dsp1-hle' in c],
                                 [dsp] if enabled else [])
                passes = json.loads((output/'ir-optimizations.json').read_text())
                self.assertEqual('dsp1_hle' in passes, enabled)
                self.assertFalse(passes['dsp1_projection_ir'])
            with self.assertRaises(ValueError):
                build_nds.generate(root/'upstream', root/'invalid', 1, False, dsp1_hle=True)

    def test_projection_math_is_independent_of_projection_ir(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            for enabled in (False, True):
                output = root / str(enabled)
                with patch.object(build_nds, 'ROOT', root), patch.object(build_nds.subprocess, 'run') as run:
                    build_nds.generate(root/'upstream', output, 1, False, dsp1_native_commands=True,
                                       phase_liveness=True, extra_phase_limit=512, projection_math=enabled)
                commands = [c.args[0] for c in run.call_args_list]
                dsp, = [c for c in commands if 'dsp1' in c]
                self.assertEqual([c for c in commands if '--experimental-projection-math' in c],
                                 [dsp] if enabled else [])
                self.assertIn('--experimental-phase-liveness', dsp)
                self.assertEqual(dsp[-2:], ['--experimental-extra-phase-limit', '512'])
                passes = json.loads((output/'ir-optimizations.json').read_text())
                self.assertEqual('projection_math' in passes, enabled)
                self.assertFalse(passes['dsp1_projection_ir'])
            with self.assertRaises(ValueError):
                build_nds.generate(root/'upstream', root/'invalid', 1, False, projection_math=True)

    def test_runtime_layout_checks_final_link(self):
        symbols = {'__itcm_start': (100, 0, 'T'), '__itcm_end': (300, 0, 'T')}
        for i, name in enumerate(('sr_call_row', 'Page', 'ReadWordMiss', 'dispatch_cache_miss',
                                  'sr_dsp1_project06_begin.isra.0', 'sr_dsp1_project06_submit')):
            symbols[name] = (100 + 20 * i, 20, 'T')
        symbols.update({'LoadSlot': (400, 10, 't'), 'call_row_slow.isra.0': (410, 20, 't')})
        validate_runtime_layout(symbols, 'transfers')
        indexed = dict(symbols, __dtcm_data_start=(600, 0, 'A'), __dtcm_data_top=(900, 0, 'A'),
                       rom_index=(600, 240, 'b'), FlushAccessOrder=(500, 20, 't'))
        validate_runtime_layout(indexed, 'rom-index')
        rrip = dict(indexed, VictimSlot=(510, 20, 't'))
        del rrip['FlushAccessOrder']
        validate_runtime_layout(rrip, 'rom-rrip')
        with self.assertRaises(ValueError):
            validate_runtime_layout(indexed, 'rom-rrip')
        with self.assertRaises(ValueError):
            validate_runtime_layout(dict(rrip, VictimSlot=(250, 20, 't')), 'rom-rrip')
        for name, value in (('rom_index', (590, 240, 'b')), ('rom_index', (700, 240, 'b')),
                            ('rom_index', None), ('FlushAccessOrder', (200, 20, 't')),
                            ('dispatch_cache_miss', (400, 20, 't'))):
            case = indexed.copy()
            if value is None:
                del case[name]
            else:
                case[name] = value
            with self.subTest(name=name, value=value), self.assertRaises(ValueError):
                validate_runtime_layout(case, 'rom-index')
        for name, value in (('LoadSlot', (90, 20, 't')), ('sr_call_row', (290, 20, 'T')),
                            ('dispatch_cache_miss', (400, 20, 't'))):
            with self.subTest(name=name), self.assertRaises(ValueError):
                validate_runtime_layout(dict(symbols, **{name: value}), 'transfers')
        del symbols['sr_dsp1_project06_submit']
        validate_runtime_layout(symbols, 'compact')
        with self.assertRaises(ValueError):
            validate_runtime_layout(symbols, 'transfers')

    def test_scene_rejects_stale_or_incomplete_reused_tree(self):
        with TemporaryDirectory() as folder:
            tree = Path(folder)
            (tree/'packed-assets').mkdir()
            asset = tree/'packed-assets/ir-3608bca1e44e.bin'
            asset.write_bytes(b'xyz')
            (tree/'compact_v2.h').write_text(
                '#define SNESRECOMP_COMPACT_SHIPPING_OUTPUT 1\n'
                '#define SNESRECOMP_COMPACT_PACKED_PAIRS 1\n'
                '#define SNESRECOMP_COMPACT_INLINE_PACKED_DISPATCH 1\n'
                '#define SNESRECOMP_COMPACT_NATIVE_SHORT_RUNS 1\n'
                '#define SNESDS_PACKED_IR_IS_RESIDENT 1\n'
                '#define SNESDS_PACKED_IR_FILE "nitro:/ir-3608bca1e44e.bin"\n'
                '#define SNESDS_PACKED_IR_BYTES 3u\n')
            (tree/'compact_v2.c').write_text('static void NativePhase1(void) {}\n'
                'cpu_offer_apu_upload(cpu, 0x81f526u, 0x2140u);\n'
                'sr_dsp1_project06_begin(); sr_dsp1_project06_read();')
            opts = dict(tuned_ir=True, projection_ir=True, native_hotpaths=True)
            with self.assertRaisesRegex(ValueError, 'tuned_ir'):
                validate_scene_generation(tree, **opts)
            (tree/'ir-optimizations.json').write_text(json.dumps(dict(tuned_ir=True,
                dsp1_projection_ir=True, native_hotpaths=True)))
            validate_scene_generation(tree, **opts)
            provenance = tree/'ir-optimizations.json'
            plain = provenance.read_text()
            # Reused code must agree with both the requested policy and the
            # emitted sites. Width variants may also retain an ordinary offer.
            path = tree/'bank81_v2.c'
            for mode in ('scalar', 'auto'):
                provenance.write_text(json.dumps(dict(json.loads(plain), startup_upload_mode=mode)))
                for compared in (False, True):
                    path.write_text('cpu_offer_ipl_stream_limit(cpu, 0x81f526u, 0x2140u, 0x10u, '
                                    '0xf524u, 0x8000u);' if compared else '')
                    for requested in ('auto', 'scalar', 'manual'):
                        with self.subTest(recorded=mode, compared=compared, requested=requested):
                            if mode == requested and compared == (mode == 'auto'):
                                info = validate_scene_generation(tree, startup_upload=requested, **opts)
                                self.assertEqual(info['startup_upload_offer'], 'compared' if compared else 'ordinary')
                            else:
                                with self.assertRaisesRegex(ValueError, 'startup_upload'):
                                    validate_scene_generation(tree, startup_upload=requested, **opts)
            valid = 'cpu_offer_ipl_stream_limit(cpu, 0x81f526u, 0x2140u, 0x10u, 0xf524u, 0x8000u);'
            provenance.write_text(json.dumps(dict(json.loads(plain), startup_upload_mode='auto')))
            for value in ('0x10u', '0xf524u', '0x8000u'):
                path.write_text(valid + valid.replace(value, '0x00u'))
                with self.assertRaisesRegex(ValueError, 'startup_upload'):
                    validate_scene_generation(tree, startup_upload='auto', **opts)
            path.write_text('cpu_offer_ipl_stream(cpu, 0x81f526u, 0x2140u, 0x10u, 0xf533u);')
            provenance.write_text(plain)
            with self.assertRaisesRegex(ValueError, 'startup_upload'):
                validate_scene_generation(tree, **opts)
            path.unlink()
            provenance.write_text(json.dumps(dict(json.loads(plain), guest_level='O2')))
            with self.assertRaisesRegex(ValueError, 'ir-optimizations'):
                validate_scene_generation(tree, **opts)
            with self.assertRaisesRegex(ValueError, 'optimization-manifest'):
                validate_scene_generation(tree, guest_level='O2', **opts)
            dsp = tree/'dsp1_program.c'
            provenance.write_text(json.dumps(dict(json.loads(plain), dsp1_hle=True)))
            with self.assertRaisesRegex(ValueError, 'dsp1_hle'):
                validate_scene_generation(tree, dsp1_hle=True, **opts)
            dsp.write_text('#define SNESRECOMP_DSP1_COMMAND_HLE 85\n')
            validate_scene_generation(tree, dsp1_hle=True, **opts)
            with self.assertRaisesRegex(ValueError, 'dsp1_hle'):
                validate_scene_generation(tree, **opts)
            dsp.write_text('#define SNESRECOMP_DSP1_COMMAND_HLE 84\n')
            with self.assertRaisesRegex(ValueError, 'dsp1_hle'):
                validate_scene_generation(tree, dsp1_hle=True, **opts)
            dsp.unlink()
            provenance.write_text(plain)
            header = tree/'compact_v2.h'
            before = header.read_text()
            header.write_text(before.replace('#define SNESRECOMP_COMPACT_PACKED_PAIRS 1\n', ''))
            with self.assertRaisesRegex(ValueError, 'packed_pairs'):
                validate_scene_generation(tree, packed_pairs=False, **opts)
            manifest = tree/'ir-optimizations.json'
            original = manifest.read_text()
            trial = dict(json.loads(original), packed_pairs=False, graph_packed_pairs=True)
            manifest.write_text(json.dumps(trial))
            validate_scene_generation(tree, packed_pairs=False, **opts)
            with self.assertRaisesRegex(ValueError, 'packed_pairs'):
                validate_scene_generation(tree, **opts)
            header.write_text(before)
            with self.assertRaisesRegex(ValueError, 'packed_pairs'):
                validate_scene_generation(tree, packed_pairs=False, **opts)
            for mode, names in [('both', ['HANDLER', 'RECORD']), ('handlers', ['HANDLER']), ('records', ['RECORD'])]:
                manifest.write_text(json.dumps(dict(json.loads(original), packed_layout=mode)))
                header.write_text(before + ''.join(f'#define SNESRECOMP_COMPACT_{name}_LAYOUT 1\n' for name in names))
                validate_scene_generation(tree, packed_layout=mode, **opts)
                with self.assertRaisesRegex(ValueError, 'packed_layout'):
                    validate_scene_generation(tree, **opts)
                header.write_text(before)
                with self.assertRaisesRegex(ValueError, 'packed_layout'):
                    validate_scene_generation(tree, packed_layout=mode, **opts)
            manifest.write_text(json.dumps(dict(json.loads(original), packed_fast_count=142)))
            with self.assertRaisesRegex(ValueError, 'packed_fast_count'):
                validate_scene_generation(tree, packed_fast_count=142, **opts)
            header.write_text(before + '#define SNESRECOMP_COMPACT_FAST_COUNT 142\n')
            validate_scene_generation(tree, packed_fast_count=142, **opts)
            fast_header = header.read_text()
            with self.assertRaisesRegex(ValueError, 'direct_routes'):
                validate_scene_generation(tree, packed_fast_count=142, direct_routes=True, **opts)
            manifest.write_text(json.dumps(dict(json.loads(manifest.read_text()), direct_routes=True)))
            with self.assertRaisesRegex(ValueError, 'direct_routes'):
                validate_scene_generation(tree, packed_fast_count=142, direct_routes=True, **opts)
            header.write_text(fast_header + '#define SNESRECOMP_COMPACT_DIRECT_ROUTES 1\n')
            validate_scene_generation(tree, packed_fast_count=142, direct_routes=True, **opts)
            with self.assertRaisesRegex(ValueError, 'direct_routes'):
                validate_scene_generation(tree, packed_fast_count=142, **opts)
            manifest.write_text(json.dumps(dict(json.loads(original), packed_fast_count=142, decision_graphs=48)))
            header.write_text(fast_header)
            with self.assertRaisesRegex(ValueError, 'decision_graphs'):
                validate_scene_generation(tree, packed_fast_count=142, decision_graphs=48, **opts)
            header.write_text(fast_header + '#define SNESRECOMP_COMPACT_DECISION_GRAPHS 48\n')
            validate_scene_generation(tree, packed_fast_count=142, decision_graphs=48, **opts)
            for stale in (0, 12):
                with self.assertRaisesRegex(ValueError, 'decision_graphs'):
                    validate_scene_generation(tree, packed_fast_count=142, decision_graphs=stale, **opts)
            # Both the recorded request and compiled header must match. Never
            # silently reuse read-only or store-only output for loop experiments.
            graph_header = header.read_text()
            for mode in ('stores', 'loops'):
                config = dict(opts, packed_fast_count=142, decision_graphs=48, wram_regions=mode)
                manifest.write_text(json.dumps(dict(json.loads(original), packed_fast_count=142,
                                                    decision_graphs=48, wram_regions=mode)))
                with self.assertRaisesRegex(ValueError, 'wram_regions'):
                    validate_scene_generation(tree, **config)
                header.write_text(graph_header + f'#define SNESRECOMP_COMPACT_WRAM_REGIONS_{mode.upper()} 1\n')
                validate_scene_generation(tree, **config)
                with self.assertRaisesRegex(ValueError, 'wram_regions'):
                    validate_scene_generation(tree, packed_fast_count=142, decision_graphs=48, **opts)
            header.write_text(header.read_text() + '#define SNESRECOMP_COMPACT_WRAM_REGIONS_STORES 1\n')
            with self.assertRaisesRegex(ValueError, 'wram_regions'):
                validate_scene_generation(tree, **config)
            manifest.write_text(json.dumps(dict(json.loads(original), packed_fast_count=142, native_select=True)))
            header.write_text(fast_header)
            with self.assertRaisesRegex(ValueError, 'native_select'):
                validate_scene_generation(tree, packed_fast_count=142, native_select=True, **opts)
            header.write_text(fast_header + '#define SNESRECOMP_COMPACT_NATIVE_SELECT 1\n')
            validate_scene_generation(tree, packed_fast_count=142, native_select=True, **opts)
            with self.assertRaisesRegex(ValueError, 'native_select'):
                validate_scene_generation(tree, packed_fast_count=142, **opts)
            header.write_text(fast_header)
            manifest.write_text(json.dumps(dict(json.loads(original), packed_fast_count=142,
                                                packed_secondary_calls=True)))
            with self.assertRaisesRegex(ValueError, 'packed_secondary_calls'):
                validate_scene_generation(tree, packed_fast_count=142, packed_secondary_calls=True, **opts)
            header.write_text(header.read_text() + '#define SNESRECOMP_COMPACT_SECONDARY_CALLS 1\n')
            validate_scene_generation(tree, packed_fast_count=142, packed_secondary_calls=True, **opts)
            manifest.write_text(json.dumps(dict(json.loads(manifest.read_text()), packed_secondary_split=86)))
            with self.assertRaisesRegex(ValueError, 'packed_secondary_split'):
                validate_scene_generation(tree, packed_fast_count=142, packed_secondary_calls=True,
                                          packed_secondary_split=86, **opts)
            header.write_text(header.read_text() + '#define SNESRECOMP_COMPACT_SECONDARY_SPLIT 86\n')
            validate_scene_generation(tree, packed_fast_count=142, packed_secondary_calls=True,
                                      packed_secondary_split=86, **opts)
            with self.assertRaisesRegex(ValueError, 'packed_secondary_calls'):
                validate_scene_generation(tree, packed_fast_count=142, **opts)
            with self.assertRaisesRegex(ValueError, 'packed_fast_count'):
                validate_scene_generation(tree, **opts)
            header.write_text(before)
            manifest.write_text(original)
            asset.write_bytes(b'zzz')
            with self.assertRaisesRegex(ValueError, 'matching packed asset'):
                validate_scene_generation(tree, **opts)
            (tree/'compact_v2.c').write_text('extern void *sr_dsp1_project06_begin(void);')
            with self.assertRaisesRegex(ValueError, 'startup_upload.*projection_transaction_sites'):
                validate_scene_generation(tree, **opts)

    def test_packed_alu_counts_calls_only(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            (root/'compact_v2.c').write_text(
                'static uint16 sr_packed_add16(CpuState *cpu, uint16 x, uint16 y) {}\n'
                'sr_packed_add8(cpu, x, y); sr_packed_sub16(cpu, x, y);')
            (root/'bank81.c').write_text('uint8 x = sr_packed_sub8(cpu, x, y);')
            evidence = generation_evidence(root)
            self.assertEqual(evidence['packed_alu_calls'], 2)
            self.assertEqual(evidence['native_alu_calls'], 1)

    def test_flag_helper_count_excludes_declarations(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            (root/'compact_v2.c').write_text(
                'static void sr_compact_a_nz8(CpuState *cpu, uint32 value) {}\n'
                'sr_compact_a_nz8(cpu, _value0); sr_compact_nz16(cpu, _value1);')
            self.assertEqual(generation_evidence(root)['compact_nz_calls'], 2)

    def test_unknown_generation_and_shared_projection(self):
        with TemporaryDirectory() as folder:
            root=Path(folder);(root/'compact_v2.h').write_text('')
            (root/'compact_v2.c').write_text('extern void *sr_dsp1_project06_begin(void);\n')
            self.assertFalse(build_nds.uses_projection(root))
            with (root/'compact_v2.c').open('a') as stream:
                stream.write('void handler(void) { sr_dsp1_project06_begin(); }')
            evidence=generation_evidence(root)
            self.assertEqual(evidence['provenance_status'],'unknown_reused_tree')
            self.assertEqual(evidence['projection_transaction_sites'],1)
            self.assertTrue(build_nds.uses_projection(root))

    def test_independent_compiler_and_storage_policy(self):
        env=dict(SMK_HOT_ARM='1',SMK_BANK_FAST_BUS='2',SMK_FAST_BUS='2',SMK_DSP_HOT_ARM='1',
                 SMK_HIROM_FAST='1',SNESDS_ROM_PAGING='1',SMK_DSP_WORD_ACCESS='1',SMK_HDMA_WORD_WRITES='1')
        p=effective_policy(env,True,True,False,True)
        self.assertEqual(p['generated_banks']['fast_bus'],2)
        self.assertEqual(p['dsp_cpp_runtime'],'ARM -O2 LTO')
        self.assertEqual(p['packed_executor'],'ARM -O2')
        self.assertEqual(p['rom_storage'],'paged')
        self.assertFalse(p['fast_resident'])
        env['SNESDS_RUNTIME_DEFS']='-DSNESDS_LTO_ITCM=1 -DSNESDS_FAST_RESIDENT=1'
        self.assertTrue(effective_policy(env,True,True,False,True)['fast_resident'])
        self.assertTrue(p['known_hirom_mapping'] and p['dsp_word_access'] and p['hdma_word_writes'])
        env['SMK_DSP_HOT_ARM']='0';env['SMK_BANK_FAST_BUS']='1'
        p=effective_policy(env,True,True,False,True)
        self.assertEqual(p['dsp_cpp_runtime'],'Thumb -Oz LTO')
        self.assertEqual(p['generated_banks']['fast_bus'],1)
        self.assertTrue(p['known_hirom_mapping'])

    def test_projection_entry_survives_lto_specialization(self):
        for suffix in ('', '.isra.0', '.constprop.1', '.isra.0.part.2'):
            self.assertTrue(build_nds.linked_projection({'sr_dsp1_project06_begin'+suffix: 1}))
        for suffix in ('_unused', '.text', '.isra'):
            self.assertFalse(build_nds.linked_projection({'sr_dsp1_project06_begin'+suffix: 1}))

    def test_itcm_uses_linked_alias(self):
        p=itcm_report(['01ff0000 A __itcm_start','01ff0021 T hot',
                       '02000000 T cold','01ff0100 A __itcm_end'],{},256)
        self.assertEqual(p['placed_symbols'],['hot'])
        self.assertEqual(p['start'],0x01ff0000)

    def test_illegal_bank_runtime_combination_fails_before_writes(self):
        with TemporaryDirectory() as folder:
            root=Path(folder)
            with self.assertRaisesRegex(ValueError,'requires runtime fast bus'):
                build_nds.pack(root,root,root/'work',1,False,None,False,'off',False,
                    1,0,True,'latest',True,False,False,False,False,None,False,False,bank_fast_bus=2)
            self.assertFalse((root/'work').exists())

if __name__=='__main__':
    unittest.main()
