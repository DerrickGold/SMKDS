#!/usr/bin/env python3
"""Coverage-gap view of a generated tree: which ROM bytes the generator decoded as code,
and which uncovered runs start right after a terminator and decode as plausible code.
Usage: gaps.py ROM meta.json [trapped-targets.txt]"""
import json, re, sys, collections

rom = open(sys.argv[1], 'rb').read()
meta = json.load(open(sys.argv[2]))
N = len(rom)

L = [2]*256
for o in (0x08,0x0A,0x0B,0x18,0x1A,0x1B,0x28,0x2A,0x2B,0x38,0x3A,0x3B,0x40,0x48,0x4A,0x4B,0x58,0x5A,0x5B,
          0x60,0x68,0x6A,0x6B,0x78,0x7A,0x7B,0x88,0x8A,0x8B,0x98,0x9A,0x9B,0xA8,0xAA,0xAB,0xB8,0xBA,0xBB,
          0xC8,0xCA,0xCB,0xD8,0xDA,0xDB,0xE8,0xEA,0xEB,0xF8,0xFA,0xFB): L[o] = 1
for hi in range(16):
    for lo, n in ((0xC,3),(0xD,3),(0xE,3),(0xF,4)): L[hi<<4|lo] = n
    if hi & 1: L[hi<<4|9] = 3
for o, n in ((0x20,3),(0x22,4),(0x44,3),(0x54,3),(0x5C,4),(0x62,3),(0x82,3),(0xF4,3),(0x14,2),(0x04,2),(0x64,2),(0x74,2)): L[o] = n
ACC_IMM = {0x09,0x29,0x49,0x69,0x89,0xA9,0xC9,0xE9}
IDX_IMM = {0xA0,0xA2,0xC0,0xE0}
TERM = {0x60,0x6B,0x40,0x4C,0x5C,0x6C,0x7C,0xDC,0x80,0x82,0xDB}
BAD = {0x00,0x02,0x42,0xDB}

def off(pc24):
    bank, addr = pc24 >> 16, pc24 & 0xFFFF
    if (bank & 0x7F) < 0x40 and addr < 0x8000: return None
    return ((bank & 0x3F) << 16 | addr) % N

def length(op, m, x):
    if op in ACC_IMM: return 2 if m else 3
    if op in IDX_IMM: return 2 if x else 3
    return L[op]

labels = {}                      # file offset -> set of (m, x)
for pc, names in meta['labels'].items():
    o = off(int(pc, 16))
    if o is None: continue
    for name in names:
        mm = re.search(r'_M([01])X([01])', name)
        labels.setdefault(o, set()).add((int(mm[1]), int(mm[2])) if mm else (0, 0))

covered = bytearray(N)
term_end = set()                 # offsets just past a decoded terminator
for o, variants in labels.items():
    for m, x in variants:
        p = o
        for _ in range(400):
            if p >= N or (p != o and p in labels): break
            op = rom[p]
            n = length(op, m, x)
            for k in range(p, min(N, p+n)): covered[k] = 1
            if op == 0xC2:
                if rom[p+1] & 0x20: m = 0
                if rom[p+1] & 0x10: x = 0
            elif op == 0xE2:
                if rom[p+1] & 0x20: m = 1
                if rom[p+1] & 0x10: x = 1
            p += n
            if op in TERM: term_end.add(p); break

def plausible(o):
    """Does a straight-line decode from o reach a return or dispatch without junk opcodes?"""
    best = None
    for m in (0, 1):
        for x in (0, 1):
            p, mm, xx = o, m, x
            for count in range(1, 200):
                if p >= N: break
                op = rom[p]
                if op in BAD: break
                n = length(op, mm, xx)
                if op == 0xC2:
                    if rom[p+1] & 0x20: mm = 0
                    if rom[p+1] & 0x10: xx = 0
                elif op == 0xE2:
                    if rom[p+1] & 0x20: mm = 1
                    if rom[p+1] & 0x10: xx = 1
                p += n
                if op in (0x60, 0x6B, 0x40, 0x7C, 0x6C, 0x4C, 0x5C):
                    if best is None or count < best[0]: best = (count, op, p - o)
                    break
    return best

per_bank = collections.defaultdict(lambda: [0, 0])
for o in range(N):
    per_bank[o >> 16][covered[o]] += 1
print("bank  decoded-as-code  not-decoded")
for b in sorted(per_bank):
    print(f" ${0xC0+b:02X}   {per_bank[b][1]:7d}       {per_bank[b][0]:7d}")
print(f" all   {sum(v[1] for v in per_bank.values()):7d}       {sum(v[0] for v in per_bank.values()):7d}")

def sweep_end(o):
    """End of the routine starting at o, when the four width assumptions agree enough."""
    ends = collections.Counter()
    for m in (0, 1):
        for x in (0, 1):
            p, mm, xx = o, m, x
            for count in range(1, 300):
                if p >= N: break
                op = rom[p]
                if op in BAD: break
                n = length(op, mm, xx)
                if op == 0xC2:
                    if rom[p+1] & 0x20: mm = 0
                    if rom[p+1] & 0x10: xx = 0
                elif op == 0xE2:
                    if rom[p+1] & 0x20: mm = 1
                    if rom[p+1] & 0x10: xx = 1
                p += n
                if op in TERM and op not in (0x80, 0x82, 0xDB):
                    ends[(p, op)] += 1
                    break
    if not ends: return None
    (end, op), votes = ends.most_common(1)[0]
    return end, op, votes

cands = {}          # routine start -> (bytes, (insns?, terminator opcode, length))
sweep_bytes = 0
o = 0
while o < N:
    if covered[o]: o += 1; continue
    start = o
    while o < N and not covered[o]: o += 1
    if start not in term_end or o - start < 2: continue
    p = start       # linear sweep: routine after routine until something does not decode
    while p < o:
        r = sweep_end(p)
        if r is None or r[0] > o or r[2] < 2: break
        cands[p] = (r[0] - p, (0, r[1], r[0] - p))
        sweep_bytes += r[0] - p
        p = r[0]
print(f"\nlinear sweep of uncovered runs that follow decoded code: {sweep_bytes} bytes look like code")
print(f"routine starts found by the sweep: {len(cands)}")
by_bank = collections.Counter(c >> 16 for c in cands)
print("  by bank:", {f"${0xC0+b:02X}": n for b, n in sorted(by_bank.items())})
NEXT = sum(1 for c, (_, r) in cands.items() if r[1] == 0x7C)
print(f"  ending in JMP (abs,X) (the script interpreter's 'next' shape): {NEXT}")

# Word evidence: how often does a candidate's 16-bit address appear in uncovered bytes of its bank?
def word_hits(c):
    b, a = c >> 16, c & 0xFFFF
    lo, hi = a & 0xFF, a >> 8
    base = b << 16
    return sum(1 for k in range(base, base + 0xFFFF) if rom[k] == lo and rom[k+1] == hi and not covered[k] and not covered[k+1])
strong = {c for c in cands if word_hits(c) > 0}
print(f"  whose address also appears as a 16-bit word in undecoded bytes of the same bank: {len(strong)}")

if len(sys.argv) > 3:
    targets = [int(t, 16) for t in open(sys.argv[3]).read().split()]
    hit = [t for t in targets if off(t) in cands]
    was_cov = [t for t in targets if covered[off(t)]]
    print(f"\ntrapped targets: {len(targets)}; were gap starts found above: {len(hit)}; already inside decoded code: {len(was_cov)}; neither: {len(targets)-len(hit)-len(was_cov)}")
    print("  missed by the gap rule:", [f"{t:06X}" for t in targets if off(t) not in cands and not covered[off(t)]])
json.dump(sorted(f"{0x80+(c>>16):02X}{c&0xFFFF:04X}" for c in cands), open(sys.argv[2] + '.candidates.json', 'w'))

# ---- Evidence view for code islands inside data (threaded-script handlers) ----
def reaches(o, limit=120):
    """Terminator opcode and byte length if some width assumption decodes cleanly to one."""
    out = None
    for m in (0, 1):
        for x in (0, 1):
            p, mm, xx = o, m, x
            for _ in range(limit):
                if p >= N: break
                op = rom[p]
                if op in BAD: break
                n = length(op, mm, xx)
                if op == 0xC2:
                    if rom[p+1] & 0x20: mm = 0
                    if rom[p+1] & 0x10: xx = 0
                elif op == 0xE2:
                    if rom[p+1] & 0x20: mm = 1
                    if rom[p+1] & 0x10: xx = 1
                p += n
                if op in (0x60, 0x6B, 0x40, 0x7C, 0x6C, 0x4C, 0x5C, 0xFC):
                    if out is None or p - o < out[1]: out = (op, p - o)
                    break
    return out

def word_sites(bank):
    """16-bit words in undecoded bytes of a bank -> list of offsets where they occur."""
    base = bank << 16
    sites = collections.defaultdict(list)
    for k in range(base, base + 0xFFFF):
        if not covered[k] and not covered[k+1]:
            sites[rom[k] | rom[k+1] << 8].append(k)
    return sites

if len(sys.argv) > 3:
    print("\ntrapped targets as word-referenced code islands:")
    ok = 0
    cache = {}
    for t in targets:
        b = off(t) >> 16
        if b not in cache: cache[b] = word_sites(b)
        hits = cache[b].get(t & 0xFFFF, [])
        r = reaches(off(t))
        good = bool(hits) and r is not None
        ok += good
        print(f"  {t:06X}: referenced as a word {len(hits):3d}x, decodes to {('%02X after %d bytes' % r) if r else 'nothing'}")
    print(f"  {ok}/{len(targets)} satisfy both")

# Candidate handler entries: undecoded addresses referenced as a word from undecoded bytes
# of the same bank, whose decode reaches the interpreter's dispatch shape or a return.
total = collections.Counter(); dispatchy = collections.Counter()
allc = []
for b in sorted(per_bank):
    ws = word_sites(b)
    for w, where in ws.items():
        if w < 0x8000: continue
        o2 = b << 16 | w
        if covered[o2]: continue
        r = reaches(o2)
        if r is None: continue
        total[b] += 1
        if r[0] in (0x7C, 0xFC): dispatchy[b] += 1; allc.append((b, w, len(where)))
print("\nundecoded word-referenced addresses that decode to a return or dispatch, by bank:")
for b in sorted(total): print(f"  ${0xC0+b:02X}: {total[b]:5d}  (of which end in JMP/JSR (abs,X): {dispatchy[b]})")
