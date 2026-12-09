#!/usr/bin/env python3
"""Exercise whole-region state against the generated fallback and race HLE."""
import argparse
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path
import subprocess
from nds_paths import scratch_dir

from check_loop_regions import CASES, ROOT, Graph, address24, declarations, generate, require, wide


def validate(report, generated):
    graph = Graph(report)
    graph.verify(declarations())
    plans = report.get('State', [])
    require(plans, 'region-state produced no plans')
    source = (generated / 'compact_v2.c').read_text()
    banks = [path.read_text() for path in generated.glob('bank*.c')]
    result = {}
    for name, pc, owner, header, end, _ in CASES:
        body = [p for p in plans if p['Owner'] == graph.roots[address24(owner)]
                and wide(p['Root'], header)]
        if name == 'SmkWalk':
            require(not body, f'unresolved callback at {pc:06X} was inlined')
            continue
        if name == 'SmkGrid':
            # The active opponent path reaches live DSP I/O. A skip-only
            # alternative does not cover that path.
            continue
        require(len(body) == 1 and wide(body[0]['End'], end), f'lost region at {pc:06X}')
        plan, = body
        symbol = plan.get('Helper')
        require(symbol and f'int {symbol}(' in source
                and any(f'if ({symbol}(cpu, _entry_s))' in text
                        or f'switch ({symbol}(cpu, _entry_s))' in text for text in [source, *banks]),
                f'missing final guard or definition at {pc:06X}')
        require(plan['CrossBlockWrites'] > 0, f'no cross-block elimination at {pc:06X}')
        result[f'{address24(pc):06x}'] = dict(name=name, helper=symbol, blocks=len(plan['Blocks']),
                                              depth=plan['MaxDepth'], writes=plan['LocalWrites'],
                                              removed=plan['RemovedWrites'], cross=plan['CrossBlockWrites'])
    return result


def run(cmd):
    process = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    if process.returncode:
        raise RuntimeError(f"{cmd[0]} failed with {process.returncode}\n{process.stdout[-4500:]}")
    return process.stdout


def host(compiler, work, label, jobs, *, graph_state=False):
    generated, build = work / (label + '-gen'), work / (label + '-host')
    firmware = ROOT / 'dsp1.bin'
    run([compiler, 'dsp1', '--firmware', firmware, '--out', generated / 'dsp1_program.c',
         '--native-commands', '--experimental-dsp1-hle', '--experimental-phase-liveness',
         '--experimental-extra-phase-limit', '512'])
    records = []
    if label == 'packed':
        assets = generated / 'packed-assets'
        run(['sh', ROOT / 'snesrecomp-nds/tools/snesds', 'pack-ir', generated, assets, '--resident-image'])
        records = list(assets.glob('ir-*.bin'))
        require(len(records) == 1, 'expected one packed record image')
    run(['cmake', '-S', ROOT / 'tests/hle', '-B', build, f'-DGENERATED={generated}', '-DREGION_STATE=ON',
         '-DGRAPH_STATE=' + ('ON' if graph_state else 'OFF')])
    run(['cmake', '--build', build, '--parallel', str(jobs)])
    return run([build / 'check_hle', ROOT / 'smk.sfc', firmware, *records])


def measurements(output, expected):
    results = {}
    for line in output.splitlines():
        if not line.startswith('region '):
            continue
        _, pc, *fields = line.split()
        require(pc not in results and f'{pc}: 512 matched' in output, f'incomplete fixture {pc}')
        results[pc] = {k: int(v) for k, v in (field.split('=') for field in fields)}
    require(results.keys() == expected.keys(), 'missing or extra measured HLE case')
    require(sum(row['nested'] for row in results.values()) > 0, 'no nested calls executed')
    return results


def check(compiler, work, jobs, *, graph_state=False, region_exits=False):
    out = {'version': 1, 'cases_per_entry': 512, 'builds': {}}
    if graph_state:
        out["graph_state"] = True
    if region_exits:
        out["region_exits"] = True
    for label in ('native', 'packed'):
        path = generate(compiler, work, label, jobs, region_state=True, graph_state=graph_state,
                        region_exits=region_exits)
        report = json.loads(path.read_text())
        plans = validate(report, work / (label + '-gen'))
        if region_exits:
            require(all('Recovery' in p and 'Addresses' in p for p in report['State']),
                    'region exit plans missing')
        fingerprint = sha256(json.dumps(report['State'], sort_keys=True).encode()).hexdigest()
        if label == 'native':
            out.update(plans=plans, plan_hash=fingerprint, total_plans=len(report['State']),
                       helpers=len({p['Helper'] for p in report['State'] if p.get('Helper')}))
        else:
            require(out['plan_hash'] == fingerprint and out['plans'] == plans, 'backend changed region plans')
        output = host(compiler, work, label, jobs, graph_state=graph_state)
        print(output, flush=True)
        rows = measurements(output, plans)
        totals = Counter()
        for row in rows.values():
            totals.update(row)
        out['builds'][label] = dict(source=report['SemanticSourceSHA256'], cases=rows, totals=totals)
        if graph_state:
            require(totals['other_exits'] > 0, 'no other state helper completed in the composed run')
            require(totals['other_starts'] == totals['other_exits'] + totals['other_retries'],
                    'unaccounted state helper invocation')
    # Entry counts depend on pre-existing backend optimizations. The visited
    # guest blocks, committed work and state transfer counts must agree.
    def work_counts(label):
        return {pc: {k: v for k, v in row.items() if k not in ('baseline', 'optimized')}
                for pc, row in out['builds'][label]['cases'].items()}
    require(work_counts('native') == work_counts('packed'), 'different paths executed')
    return out


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--compiler', type=Path, help='path to a built v2regen')
    parser.add_argument('--out', type=Path, help='save the small JSON summary')
    parser.add_argument('--jobs', type=int, default=6)
    parser.add_argument('--graph-state', action='store_true',
                        help='add graph state elimination and compare with every helper enabled')
    parser.add_argument('--region-exits', action='store_true',
                        help='enable checked index steps and resumable region exits')
    args = parser.parse_args()
    if args.jobs < 1:
        parser.error('--jobs must be positive')
    with scratch_dir(prefix='smk-state-') as name:
        work = Path(name)
        compiler = args.compiler.resolve() if args.compiler else work / 'v2regen'
        if not args.compiler:
            subprocess.run(['go', 'build', '-o', compiler, './cmd/v2regen'],
                           cwd=ROOT / 'snesrecomp-go', check=True)
        result = check(compiler, work, args.jobs, graph_state=args.graph_state, region_exits=args.region_exits)
    if args.out:
        args.out.write_text(json.dumps(result, indent=2, sort_keys=True) + '\n')


if __name__ == '__main__':
    main()
