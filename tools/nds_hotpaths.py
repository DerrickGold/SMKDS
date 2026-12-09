"""Apply the Mario Kart port’s verified NDS speed profile to generated C."""
from collections import Counter
from hashlib import sha256
import re

starts = {'C76F','C7BA','C7F2','E53E'}
status = {'C79B','C85A','C8E5','CA67','E561'}
results = {'C7A1','C860','C86A','C8EB','C8F5','CA6D','E567'}
# Fingerprint the 68 projection blocks from the lockstep-verified build,
# including the port operations extracted from the compact helper bodies.
projection_digest = '9215615e429d550d110817f4902eb54690e5e772f8047a71f1a8b870c206e8ca'
allowed_macros = {
    '00ce12f784085220e001153d', '1f37bf74e8bbca2f9428534a', '8fc341ac192dd2773a1cef7e',
    '3ec4a8c4a570826f20edb538', '48e411eb2582d882382ad045', '6c766bbdd3db20e118481506',
    '7c31d7c12f1deeafeeac9ec3', 'e0abf137c9689395deceaf53', 'd3d8d91367c15ee9ff6c6896',
    'da18db7c6373dc2e524fc6ac', '7bc57377c0875d3c12704d48',
}
trace = re.compile(r'cpu_trace_block\(cpu, 0x80([\dA-F]{4})\);')
boundary = re.compile(r'\n(?:  L[^\n]*:|\})')
macro_call = re.compile(r'^( +)(sr_compact_(?:macro|op)_([a-f\d]+))\(cpu, (.*)\);$', re.M)
port_write = re.compile(r'(?m)^( *)cpu_write(8|16)\(cpu, cpu->DB, \(uint16\)\(0x6000u?\), (\w+)\);$')
port_read = re.compile(r'cpu_read(8|16)\(cpu, ([^,]+), \(uint16\)\((0x[67]000u?)\)\)')
declarations = '''
/* Experimental direct $06 lowering for known SMK command sites. */
struct Dsp1;
extern struct Dsp1 *sr_dsp1_project06_begin(CpuState *, uint8_t);
extern void sr_dsp1_project06_submit(struct Dsp1 *, uint16_t, uint16_t, uint16_t);
extern uint16_t sr_dsp1_project06_read(CpuState *, uint8_t, uint16_t, unsigned);
'''

def expand(compact, m):
    indent, name, digest, actual = m.groups()
    if digest not in allowed_macros or not re.search(r'\b0x[67]000u\b', actual):
        return m.group()
    definition = re.search(rf'^NOINLINE void {name}\(CpuState \*cpu, ([^)]*)\) \{{\n', compact,re.M)
    assert definition, name
    depth, end = 1, definition.end()
    while depth:
        c = compact[end]
        depth += (c == '{') - (c == '}')
        end += 1
    args = actual.split(', ')
    formals = [arg.split()[-1] for arg in definition.group(1).split(', ')]
    assert len(args) == len(formals), (name,args,formals)
    substitutions = dict(zip(formals,args))
    body = re.sub(r'_operand\d+',
                  lambda t: substitutions[t.group()], compact[definition.end():end-1]).rstrip()
    return indent+'{\n'+'\n'.join(indent+'  '+line for line in body.splitlines())+'\n'+indent+'}'

def lower(totals, text, pc, serial):
    if pc in starts:
        used = 0
        device, x, y = (f'_project_{key}{serial}' for key in ('device','x','y'))
        def write(m):
            nonlocal used
            indent, width, value = m.groups()
            step, used = used, used+1
            if step == 0:
                assert width == '8', (pc,m.group())
                declarations = [
                    f'struct Dsp1 *{device} = sr_dsp1_project06_begin(cpu, (uint8_t){value});',
                    f'uint16_t {x}, {y};',
                    f'if (!{device}) {m.group().strip()}',
                ]
                return indent + ('\n' + indent).join(declarations)
            assert width == '16', (pc,m.group())
            fast = f'{(x,y)[step-1]} = {value};' if step < 3 else f'sr_dsp1_project06_submit({device}, {x}, {y}, {value});'
            return f'{indent}if ({device}) {fast}\n{indent}else {m.group().strip()}'
        text = port_write.sub(write, text)
        assert used == 4, (pc,used,text)
    else:
        def read(m):
            width, bank, address = m.groups()
            return f'sr_dsp1_project06_read(cpu, {bank}, {address}, {int(width)//8}u)'
        text, used = port_read.subn(read, text)
        if not used:  # Other M/X variants decode different instructions.
            assert pc in {'C860','C86A','C8EB','C8F5'}, (pc,text)
            return None
    totals[pc]+=1
    return text


def optimize_projection(generated):
    """Lower only the projection blocks proved in lockstep."""
    compact_file = generated / "compact_v2.c"
    compact = compact_file.read_text()
    blocks = {}
    signatures = []
    for file in sorted([*generated.glob("bank80*_v2.c"), compact_file]):
        source = compact if file == compact_file else file.read_text()
        sites = []
        for serial, match in enumerate(trace.finditer(source)):
            pc = match.group(1)
            if pc not in starts | status | results:
                continue
            end = boundary.search(source, match.end())
            if end is None:
                print(f"Keeping ordinary DSP-1 accesses because block ${pc} has no end.")
                return False
            raw = source[match.end():end.start()]
            try:
                body = macro_call.sub(lambda m: expand(compact, m), raw)
            except (AssertionError, KeyError, IndexError):
                print(f"Keeping ordinary DSP-1 accesses because block ${pc} uses different helpers.")
                return False
            sites.append((match.end(), end.start(), body, pc, serial))
            signatures.append((pc, body))
        if sites:
            blocks[file] = (source, sites)

    digest = sha256()
    for pc, body in sorted(signatures):
        digest.update(pc.encode() + b'\0' + body.encode() + b'\0')
    if digest.hexdigest() != projection_digest:
        print("Keeping ordinary DSP-1 accesses because the projection blocks changed.")
        return False

    totals = Counter()
    for file, (source, sites) in blocks.items():
        for begin, end, body, pc, serial in reversed(sites):
            result = lower(totals, body, pc, serial)
            if result is not None:
                source = source[:begin] + result + source[end:]
        include_end = source.index('\n', source.index('#include "snesrecomp/game/generated_support.h"'))
        file.write_text(source[:include_end + 1] + declarations + source[include_end + 1:])
    assert all(totals[pc] == 4 for pc in starts), totals
    assert status | results <= totals.keys(), totals
    return True


def inline_hot_helpers(generated, profile):
    """Inline selected compact helpers that have a self-contained body."""
    c_file = generated / "compact_v2.c"
    header = generated / "compact_v2.h"
    c, h = c_file.read_text(), header.read_text()
    bodies = {m[1]: m for m in re.finditer(
        r'^NOINLINE void (sr_compact_(?:op|macro)_[0-9a-f]+)\(([^\n]*)\) \{\n', c, re.M)}
    ranges = []
    for name in profile.read_text().splitlines():
        if name not in bodies:
            continue
        m = bodies[name]
        depth = 1
        for token in re.finditer(r'"(?:[^"\\]|\\.)*"|/\*.*?\*/|[{}]', c[m.end():], re.S):
            if token[0] == '{':
                depth += 1
            elif token[0] == '}':
                depth -= 1
                if depth == 0:
                    break
        if depth:
            raise ValueError(f"unterminated compact helper {name}")
        finish = m.end() + token.end()
        body = c[m.end():finish - 1]
        declaration = f"void {name}({m[2]});"
        if 'sr_compact_' in body or re.search(r'^[\t ]*#', body, re.M) or h.count(declaration) != 1:
            continue
        inline = f"static inline __attribute__((always_inline)) void {name}({m[2]}) {{\n{body}}}"
        h = h.replace(declaration, inline, 1)
        ranges.append((m.start(), finish))
    for first, last in sorted(ranges, reverse=True):
        c = c[:first] + c[last:]
    c_file.write_text(c)
    header.write_text(h)
    print(f"Inlined {len(ranges)} profiled instruction helpers.")
