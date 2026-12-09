#!/usr/bin/env python3
"""Check full guest iterations against the race HLE contracts, without a replay."""
import argparse
from collections import Counter, deque
from hashlib import sha256
import json
from pathlib import Path
import subprocess
from nds_paths import scratch_dir

from nds_build_manifest import race_hle_banks

ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / 'recomp/nds-race.hle'


def require(condition, message):
    if not condition:
        raise ValueError(message)


def declarations():
    source = (ROOT / 'port/hle/race.c').read_text()
    sites = {}
    for bank, path in race_hle_banks(CONFIG):
        for line in path.read_text().splitlines():
            words = line.split('#')[0].split()
            if words[:1] != ['hle_func_if']:
                continue
            _, pc, name, ready, _ = words
            addr = int(bank + pc, 16)
            require(addr not in sites and f'RecompReturn {name}(' in source
                    and f'bool {ready}(' in source, f'invalid HLE declaration {line}')
            sites[addr] = name
    return sites


# Each tuple is a call site, its target, and the path required in the child.
# Integers are ordered instruction checkpoints. None means a guarded callback.
# Keep addresses and HLE contracts here, outside the compiler.
CASES = (
    ('SmkKarts', 0x877B, 0x877B, 0x877E, 0x8796, [
        [(0x8783, 0x879A, [(0x879A, 0x87D9, [])]),
         (0x8786, 0x890D, [0x8986]), 0x8794],
        [0x8794]]),
    ('SmkGrid', 0xA2A3, 0xA2A3, 0xA2A6, 0xA2CF, [
        [(0xA2B1, 0xAD48, [
            (0xAD4C, 0xB1BE, [0xB3B7, (0xB3F1, 0xB49D, [0xB520]), 0xB425]),
            (0xAD4F, 0xAF8F, []), (0xAD52, 0xA4D0, []), (0xAD5A, 0xB7EB, [])]),
         0xA2B4, 0xA2CD]]),
    ('SmkScan', 0x8E60, 0x8E60, 0x8E6D, 0x8E88, [
        [(0x8E79, 0x8EED, []), 0x8E86]]),
    ('SmkScan', 0x8E91, 0x8E91, 0x8E9E, 0x8EBC, [
        [(0x8EAD, 0x8F82, []), 0x8EBA]]),
    ('SmkTimers', 0xF8F8, 0xF8F8, 0xF906, 0xF90A, [
        [(0xF901, 0xF90A, []), 0xF905]]),
    ('SmkPairs', 0x819751, 0x819751, 0x81976A, 0x819771, [
        [(0x819766, 0x8197E1, [0x819829]), 0x819769],
        [(0x819772, 0x81982A, [0x819866]), 0x819775, 0x819769]]),
    ('SmkNearby', 0x8196E3, 0x8196E3, 0x819714, 0x819718, [
        [(0x81970E, 0x81979D, []), 0x819711, 0x819713]]),
    ('SmkWalk', 0xBAE9, 0xBA97, 0xBAE9, 0xBB27, [
        [(0xBB22, None, []), 0xBB25]]),
    ('SmkWalk', 0xBB7E, 0xBB2C, 0xBB7E, 0xBBC7, [
        [(0xBBB2, None, []), 0xBBB5], [(0xBBC2, None, []), 0xBBC5]]),
)


def address24(pc):
    return 0x800000 + pc if pc <= 0xFFFF else pc


def wide(key, pc):
    return key == dict(Address=address24(pc), M=0, X=0)


class Graph:
    def __init__(self, report):
        require(report['Version'] == 1, 'unknown loop report version')
        self.nodes = report['Nodes']
        self.fragments = report['Fragments']
        self.loops = report['Loops']
        self.roots = {n['Start']['Address']: i for i, n in enumerate(self.nodes)
                      if n['Owner'] == i and not n['Start']['M'] and not n['Start']['X']}

    def node(self, idx):
        require(0 <= idx < len(self.nodes), f'invalid block {idx}')
        return self.nodes[idx]

    def enter(self, scope, index, step):
        """Follow the real invocation edge and return only to its own continuation."""
        site, target, children = step
        caller = self.node(index)
        require(wide(caller['Last'], site), f'wrong calling width at {site:04X}')
        edges = scope.get('Guards' if target is None else 'Calls', [])
        matches = [e for e in edges if e['At'] == index
                   and wide(self.node(e['Resume'])['Start'], site + 3)]
        require(len(matches) == 1, f'missing or ambiguous continuation at {site:04X}')
        edge, contract = matches[0], caller['Site']
        resume, fragment = edge['Resume'], edge['Fragment']
        require(self.node(resume)['Owner'] == caller['Owner'] and resume in scope['Members']
                and any(r['To'] == resume and r['Fragment'] == fragment
                        for r in contract['Resumes']), f'foreign resume at {site:04X}')
        if target is None:
            resumes = contract['Resumes']
            require(fragment == contract['Entry'] == -1 and contract['Kind'] == 'indexed'
                    and len(resumes) == 4 and [r['To'] for r in resumes if r.get('Guarded')] == [resume]
                    and all(any(x == dict(At=index, To=r['To'], Reason='indexed_call')
                                for x in scope['Exits']) for r in resumes),
                    f'lost live callback or alternate-width exit at {site:04X}')
            return resume, [f'{site & 65535:04X} callback']
        require(fragment >= 0 and contract['Kind'] == 'jsr', f'unmatched call at {site:04X}')
        child = self.fragments[fragment]
        entry = child['Entry']
        require(entry == contract['Entry'] == self.roots[address24(target)]
                and wide(contract['Target'], target), f'wrong child at {site:04X}')
        path = self.walk(child, entry, children, False)
        return resume, [f'{site & 65535:04X} call'] + path

    def walk(self, scope, start, steps, loop):
        """Find one connected path with exactly the specified calls in order.

        Never step past the backedge to collect checkpoints on another lap.
        Branch choices are structural. This makes no assumption about live RAM.
        """
        members = set(scope['Members'])
        pending = deque([(start, 0, [])])
        seen = set()
        while pending:
            idx, pos, path = pending.popleft()
            if loop and idx == start and path:
                if pos == len(steps):
                    return path + ['back']
                continue
            if (idx, pos) in seen or idx not in members:
                continue
            seen.add((idx, pos))
            n = self.node(idx)
            path = path + [f"{n['Start']['Address'] & 65535:04X}"]
            if pos < len(steps) and isinstance(steps[pos], int) and address24(steps[pos]) in n['PCs']:
                pos += 1
            if not loop and idx in scope['Returns'] and pos == len(steps):
                require(n.get('Return') == 'rts' and not n['Last']['M'] and not n['Last']['X'],
                        'wrong return contract')
                return path + [f"{n['Last']['Address'] & 65535:04X} rts"]
            if 'Site' in n:
                if (pos < len(steps) and isinstance(steps[pos], tuple)
                        and wide(n['Last'], steps[pos][0])):
                    to, child = self.enter(scope, idx, steps[pos])
                    pending.append((to, pos+1, path+child))
                continue
            if n.get('Tail'):
                require(dict(At=idx, To=-1, Reason='indexed_tail') in scope['Exits'],
                        'an indexed jump lost its fallback')
            for to in n.get('Next', []):
                pending.append((to, pos, path))
        raise ValueError(f"no complete path from {self.node(start)['Start']['Address']:06X} through {steps}")

    def check_case(self, name, address, owner, header, exit_pc, paths):
        root = self.roots[address24(owner)]
        found = [(l, i) for l in self.loops for i in l['Members']
                 if self.node(i)['Owner'] == root and wide(self.node(i)['Start'], header)]
        require(len(found) == 1, f'{name} at {address:04X} has {len(found)} matching loops')
        scope, head = found[0]
        require(any(e['To'] >= 0 and e['Reason'] == 'branch'
                    and self.node(e['To'])['Owner'] == root
                    and wide(self.node(e['To'])['Start'], exit_pc)
                    and e['To'] in self.node(e['At'])['Next'] and e['To'] not in scope['Members']
                    for e in scope['Exits']), f'{name} lost exit at {exit_pc:04X}')
        if name == 'SmkScan':
            # The seed and body share a child. Its two returns resume at
            # different PCs and the seed is outside the recurring region.
            body, = scope['Calls']
            seed = 0x8E6A if address == 0x8E60 else 0x8E9B
            require(any(n['Owner'] == root and i not in scope['Members'] and wide(n['Last'], seed)
                        and any(r['To'] == head and r['Fragment'] == body['Fragment']
                                for r in n['Site']['Resumes']) for i,n in enumerate(self.nodes)),
                    f'{name} seed continuation lost')
        return dict(name=name, header=f'{address24(header):06X}', exit=f'{address24(exit_pc):06X}',
                    local=len(scope['Members']), expanded=scope['ExpandedBlocks'],
                    instructions=scope['ExpandedInstructions'], indexed_tails=scope['IndexedTailSites'],
                    callbacks=len(scope.get('Guards', [])),
                    paths=[self.walk(scope, head, path, True) for path in paths])

    def verify(self, hooks):
        cases = {}
        for case in CASES:
            name, address = case[:2]
            require(hooks.get(address24(address)) == name, f'outdated fixture {name}')
            cases[f'{address24(address):06X}'] = self.check_case(*case)
        # Negative control. The raster IRQ has an indexed call and a long
        # return. Its table targets are never candidate return addresses.
        idx = self.roots[0x80801F]
        irq = self.node(idx)
        resume, = irq['Site']['Resumes']
        after = self.node(resume['To'])
        require(hooks.get(0x80801F) == 'SmkRaster' and resume.get('Guarded')
                and after['Start'] == dict(Address=0x808032, M=1, X=1)
                and after['Return'] == 'rtl' and len(irq['External']) >= 2
                and not any(idx in l['Members'] for l in self.loops), 'invalid raster IRQ graph')
        return cases


def analyze(paths):
    hooks = declarations()
    result = {'version': 1, 'hle_source': sha256((ROOT / 'port/hle/race.c').read_bytes()).hexdigest()}
    for label, path in zip(('native', 'packed', 'hooks'), paths, strict=True):
        report = json.loads(path.read_bytes())
        result[label + '_source'] = report.pop('SemanticSourceSHA256')
        graph = Graph(report)
        if label == 'hooks':
            # Only this control uses the existing observed dispatch files. A hooked
            # entry must never prove that a caller can cross it unconditionally.
            guarded = {pc for pc in hooks if pc in graph.roots and
                       graph.node(graph.roots[pc]).get('Boundary') == 'conditional_hook'}
            require(guarded == set(hooks), f'missing entry guard for {set(hooks) - guarded}')
            entries = {graph.roots[pc] for pc in guarded}
            require(all(f['Entry'] not in entries for f in graph.fragments), 'called through a conditional replacement')
            result['guarded_control_entries'] = len(guarded)
            continue
        digest = sha256(json.dumps(report, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        cases = graph.verify(hooks)
        if label == 'native':
            result.update(graph_sha256=digest, stats=report['Stats'], cases=cases)
            interior = {n['Start']['Address'] for n in graph.nodes
                        if not n['Start']['M'] and not n['Start']['X']}
            coverage = {f'{pc:06X}': dict(name=name, location=(
                'entry' if pc in graph.roots else 'interior' if pc in interior else 'missing'))
                for pc, name in sorted(hooks.items())}
            result['locations'] = Counter(row['location'] for row in coverage.values())
            result['inventory'] = coverage
        else:
            require(result['graph_sha256'] == digest and cases == result['cases'],
                    'packed selection changed the graph')
            require(result['native_source'] != result['packed_source'], 'identical builds supplied')
        del graph, report
    return result


def generate(compiler, directory, label, jobs, *, region_state=False, graph_state=False, region_exits=False):
    """Run the same semantic passes with native blocks and packed blocks.

    The two measured configurations omit every hook and dispatch observation.
    The third checks barriers with the usual observed roots and race hooks.
    """
    cfg, out = directory / (label + '-cfg'), directory / (label + '-gen')
    cfg.mkdir()
    out.mkdir()
    for path in (ROOT / 'recomp').glob('*.cfg'):
        (cfg / path.name).write_text(''.join(line for line in path.read_text().splitlines(True)
                                           if not line.lstrip().startswith('hle_func')))
    (cfg / 'compact-code.json').write_text('"shipping"\n')
    rom = ROOT / 'smk.sfc'
    if label != 'native':
        reset = int.from_bytes(rom.read_bytes()[0xfffc:0xfffe], 'little')
        (cfg / 'compact-hot-pcs.txt').write_text(f'{reset:06X}\n')
    report = directory / (label + '.json')
    cmd = [compiler, 'regen', '--rom', rom, '--cfg-dir', cfg, '--out-dir', out,
           '--jobs', str(jobs), '--compact-code', '--allow-stubs', '--experimental-stored-targets',
           '--experimental-threaded-targets', '--experimental-parked-waits', '--experimental-internal-tails']
    if label == 'hooks':
        for bank, path in race_hle_banks(CONFIG):
            with (cfg / f'bank{bank}.cfg').open('a') as stream:
                stream.write('\n' + path.read_text())
        for path in sorted((ROOT / 'observed').glob('*.json')):
            cmd.extend(['--observed-dispatches', path])
    cmd.extend(['--experimental-tuned-ir', '--experimental-dsp1-projection-ir',
                '--experimental-direct-routes', '--experimental-native-select',
                '--experimental-decision-graphs=48', '--experimental-wram-regions=loops',
                '--experimental-native-short-runs'])
    if label != 'native':
        cmd.extend(['--experimental-native-hotpaths', '--experimental-compact-alu=packed',
                    '--experimental-compact-nz', '--experimental-inline-packed-dispatch',
                    '--experimental-packed-fast-count=130', '--experimental-packed-secondary-calls',
                    '--experimental-packed-secondary-split=86', '--experimental-packed-layout=both',
                    '--experimental-packed-flow', '--experimental-packed-families'])
    cmd.extend(['--experimental-semantic-ir=fusion,summaries,calls,scalars,graphs,partial,live,'
                'boundaries,profit,nested,loops,chains,entries,proofs,shared-calls,callbacks,'
                'beam-polls,ppu-writes,interrupt-frames,interrupt-dispatch,interrupt-phases,'
                'interrupt-dma,interrupt-registers,shared-proofs' + (',region-state' if region_state else '')
                + (',graph-state' if graph_state else '') + (',region-exits' if region_exits else ''),
                '--loop-region-report', report])
    if region_state:
        cmd.extend(['--funcs-out', out / 'funcs.h'])
    run = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    require(run.returncode == 0, run.stdout[-2500:])
    calls = sum(p.read_bytes().count(b'sr_compact_run_block(') for p in out.glob('*.c'))
    require((calls > 0) == (label != 'native'), f'{label} did not exercise intended backend')
    print(f'{label} generated {calls} packed block calls', flush=True)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--compiler', type=Path, help='path to a built v2regen')
    parser.add_argument('--reports', nargs=3, type=Path, metavar=('NATIVE', 'PACKED', 'HOOKS'),
                        help='reuse three existing JSON reports')
    parser.add_argument('--out', type=Path, help='save the compact result and path witnesses')
    parser.add_argument('--jobs', type=int, default=6)
    args = parser.parse_args()
    with scratch_dir(prefix='smk-loop-') as name:
        work = Path(name)
        paths = args.reports
        if not paths:
            compiler = args.compiler.resolve() if args.compiler else work / 'v2regen'
            if not args.compiler:
                subprocess.run(['go', 'build', '-o', compiler, './cmd/v2regen'],
                               cwd=ROOT / 'snesrecomp-go', check=True)
            paths = [generate(compiler, work, label, args.jobs) for label in ('native', 'packed', 'hooks')]
        result = analyze(paths)
    if args.out:
        args.out.write_text(json.dumps(result, indent=2, sort_keys=True) + '\n')
    for pc, case in result['cases'].items():
        print(f"{pc} {case['name']}   {case['local']} local, {case['expanded']} expanded, "
              f"{case['callbacks']} guarded callback sites")
    print(f"Static HLE locations {dict(result['locations'])}")
    print(f"Hooked control passed for {result['guarded_control_entries']} entry points")


if __name__ == '__main__':
    main()
