"""Compile the static subset of the packed stream as ordinary Thumb functions."""
import re
import collections
import subprocess
import json

from nds_race_layout import _race_paths

CALL = re.compile('sr_compact_run(_block)?\\(cpu, SNESDS_PACKED_IR_DATA \\+ (0x[0-9a-f]+)u(?:, (0x[0-9A-Fa-f]+u|\\w+))?\\);')


def prepare(g, obj, work, env, flags, graph, asset):
    """Specialize straight-line handlers with their exact immutable operands.

    The original packed executor remains linked. Restrict the probe to bank
    calls whose record address is literal. Preserve any block-entry checks.
    """
    code = asset.read_bytes()
    text = (g / 'compact_v2.c').read_text()
    pre = text[:text.index('#include "compact_v2.h"') + len('#include "compact_v2.h"')] + '\n'
    handler = re.compile('^        SR_COMPACT_RUN_CASE\\((\\d+)\\) \\{\\n(.*?)^            SR_COMPACT_RUN_NEXT\\(\\);\\n        \\}', re.M | re.S)
    cases = {int(num): block for num, block in handler.findall(text)}
    if len(cases) < 250:
        raise ValueError('Expected the restored packed handler table')

    def native(pos):
        begin = pos
        steps = []
        while code[pos]:
            op = code[pos]
            pos += 1
            if op == 255:
                op = int.from_bytes(code[pos:pos + 2], 'little')
                pos += 2
            body = cases[op]

            def literal(m):
                nonlocal pos
                size = int(m[1])
                v = int.from_bytes(code[pos:pos + size], 'little')
                pos += size
                return str(v) + 'u;'
            body = re.sub('sr_compact_read_operand\\(code, ([1-4])\\);\\s*code \\+= \\1;', literal, body)
            if re.search('\\b(code|return|goto|break|continue)\\b', body):
                raise ValueError(body)
            steps.append('{\n' + body + '}\n')
        if not steps:
            raise ValueError('Empty compact record')
        return ('void BenchRun%d(CpuState *cpu,const uint8 *unused) {\n(void)unused;\n' % begin + ''.join(steps) + '}\n', len(steps))

    distance, loops = _race_paths(graph)
    refs = collections.defaultdict(list)
    files = {f: f.read_text() for f in sorted(g.glob('*.c')) if f.name.startswith('bank')}
    boundary = re.compile('^(?:\\s*L_\\w+:|RecompReturn\\s)|cpu_trace_block\\(cpu, (0x\\w+?)u?\\)|' + CALL.pattern, re.M)
    for f, src in files.items():
        pc = None
        for m in boundary.finditer(src):
            trace, block, off, loc = m.groups()
            if trace or block:
                raw = trace or loc
                pc = int(raw.rstrip('u'), 16) if raw.startswith('0x') else None
            elif off is None:
                pc = None
            if off:
                refs[int(off, 16)].append(pc)

    # No replay input. Favor static loops, proximity to race roots and fan-in.
    def rank(offset):
        points = set((p for p in refs[offset] if p in distance))
        if not points:
            return 0
        return max(((5 if p in loops else 1) / (8 + distance[p]) for p in points)) * (4 + min(12, len(points)))

    candidates = sorted((o for o in refs if rank(o)), key=lambda o: (-rank(o), o))
    print('eligible', len(candidates), 'of', len(refs), flush=True)
    bodies = {off: native(off) for off in candidates[:900]}

    def compile_sizes(name, selected):
        f = obj / (name + '.c')
        f.write_text(pre + ''.join((bodies[k][0] for k in selected)))
        out = f.with_suffix('.o')
        subprocess.run(['arm-none-eabi-gcc', *flags, '-Werror=implicit-function-declaration', '-c', f, '-o', out], env=env, cwd=work, check=True)
        return out

    test = compile_sizes('sizes', bodies)
    sizes = {}
    for line in subprocess.check_output(['arm-none-eabi-nm', '-S', test], text=True).splitlines():
        fields = line.split()
        if len(fields) == 4 and fields[3].startswith('BenchRun'):
            sizes[int(fields[3].removeprefix('BenchRun'))] = int(fields[1], 16)
    test.unlink()
    test.with_suffix('.c').unlink()
    # Leave headroom for interworking veneers. The page linker enforces 24 KiB.
    pages = [[], [], []]
    used = [12] * 3
    for off in bodies:
        slot = min(range(3), key=used.__getitem__)
        size = ((sizes[off] + 3) & ~3) + 4
        if used[slot] + size <= 23300:
            pages[slot].append(off)
            used[slot] += size
    order = sum(pages, [])
    index = {o: j for j, o in enumerate(order)}
    print('native offsets', len(order), 'call sites', sum((len(refs[o]) for o in order)), 'size', used, flush=True)
    if len(order) <= 100:
        raise ValueError('Insufficient native candidates for a representative probe')

    def switch(m):
        block, off, pc = m.groups()
        if int(off, 16) not in index:
            return m[0]
        prefix = 'sr_compact_run_enter_block(cpu, ' + pc + '); ' if block else ''
        return 'do { %sBenchInvoke(cpu, SNESDS_PACKED_IR_DATA + %su, %du); } while(0);' % (prefix, off, index[int(off, 16)])

    for f, src in files.items():
        dst = CALL.sub(switch, src)
        if dst != src:
            header = '#include "compact_v2.h"'
            if header not in dst:
                raise ValueError(f'Missing compact header in {f}')
            f.write_text(dst.replace(header, header + '\nvoid BenchInvoke(CpuState *,const uint8 *,unsigned);', 1))
    plan = []
    for i, page in enumerate(pages):
        name = 'bench_page_' + str(i)
        (obj / (name + '.c')).write_text(pre + ''.join((bodies[o][0] for o in page)))
        plan.append(dict(entries=['BenchRun%d' % o for o in page], objects=[name + '.o']))
    (obj / 'native.json').write_text(json.dumps(pages))
    return plan
