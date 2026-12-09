"""Choose Mario Kart's native blocks and preloaded records from the static IR graph."""
from collections import Counter, defaultdict
from heapq import heappop, heappush
import re

RACE_SELECTOR = 0x808062
RACE_ROOTS = (0x808067, 0x80810C, 0x808136)
RESULTS_ROOT = 0x8080DE
RECORD = re.compile(
    r"^#define (sr_compact_sequence_[0-9a-f]{24}) \(sr_compact_run_data \+ \d+u\) "
    r"/\* (\d+) bytes, pc \$([0-9A-F]{6}) \*/$", re.M
)
RECORD_SITE = re.compile(
    r"^\s*(?:L_\w+:|\})|^RecompReturn\b|"
    r"cpu_trace_block\(cpu, 0x([\da-fA-F]{6})u?\)|"
    r"sr_compact_run_block\(cpu, sr_compact_sequence_[0-9a-f]{24}, 0x([\da-fA-F]{6})u\)|"
    r"sr_compact_run\(cpu, (sr_compact_sequence_[0-9a-f]{24})\)", re.M
)


def _records(generated):
    header = (generated / "compact_v2.h").read_text()
    return [(name, int(size), int(pc, 16)) for name, size, pc in RECORD.findall(header)]


def _selector_groups(report):
    prefix = f"dispatch-{RACE_SELECTOR:06X}-"
    return {group["roots"][0]: group for group in report["groups"]
            if group["name"].startswith(prefix)}


def _race_paths(report):
    groups = _selector_groups(report)
    if not all(root in groups for root in RACE_ROOTS):
        raise ValueError("race entries are missing from the IR selector report")
    entries = {routine["pc"] for routine in report["routines"]}

    def entry(pc):
        return pc if pc in entries else pc ^ 0x800000

    graph = defaultdict(dict)
    loops = set()
    for routine in report["routines"]:
        inventory = routine.get("inventory")
        pc = routine["pc"]
        if "shared_body_owner_pc" in routine:
            graph[pc][routine["shared_body_owner_pc"]] = 0
        if inventory is None:
            continue
        blocks = inventory["blocks"]
        graph[pc][blocks[inventory["entry"]]["pc"]] = 0
        for block in blocks:
            for target in block.get("successors", ()):
                graph[block["pc"]][blocks[target]["pc"]] = 1
        for reference in inventory.get("references", ()):
            graph[pc][entry(reference["to"])] = 4
        for loop in inventory.get("loops", ()):
            if len(loop["blocks"]) <= 12:
                loops.update(blocks[index]["pc"] for index in loop["blocks"])

    # A rooted interrupt path can contribute every frame. Stop at the main
    # mode selector to avoid ranking all sibling modes as race code.
    queue = sorted([(0, pc) for pc in RACE_ROOTS] + [
        (4, entry(vector["pc"])) for vector in report["vector_roots"]
        if "NMI" in vector["group"] or "IRQ" in vector["group"]
    ])
    distance = {}
    while queue:
        cost, pc = heappop(queue)
        if pc in distance:
            continue
        distance[pc] = cost
        if pc != RACE_SELECTOR:
            for target, weight in graph[pc].items():
                if target not in distance:
                    heappush(queue, (cost + weight, target))

    race_entries = {pc for root in RACE_ROOTS for pc in groups[root]["known_entries"]}
    for routine in report["routines"]:
        if routine["pc"] in race_entries:
            for block in (routine.get("inventory") or {}).get("blocks", ()):
                distance.setdefault(block["pc"], 48)
    return distance, loops


def native_blocks(report, generated, budget):
    """Rank blocks without using replay samples. Record bytes proxy for native size."""
    distance, loops = _race_paths(report)
    costs = Counter()
    fan_in = Counter()
    for _, size, pc in _records(generated):
        if pc in distance:
            costs[pc] += size
    for routine in report["routines"]:
        for reference in (routine.get("inventory") or {}).get("references", ()):
            if reference["from"] in distance:
                fan_in[reference["to"]] += 1

    def priority(pc):
        loop_weight = 4 if pc in loops else 1
        # Cap fan-in so speculative M/X variants cannot dominate ranking.
        return loop_weight * (8 + min(12, fan_in[pc])) / (8 + distance[pc])

    selected = []
    remaining = budget
    for pc in sorted(costs, key=lambda pc: (-priority(pc), pc)):
        if costs[pc] <= remaining:
            remaining -= costs[pc]
            selected.append(pc)
    return selected, budget - remaining


def preload_records(report, generated):
    """Preload race and results records. Keep every other record pageable."""
    distance, _ = _race_paths(report)
    results = set(_selector_groups(report)[RESULTS_ROOT]["known_entries"])
    for routine in report["routines"]:
        if routine["pc"] in results:
            for block in (routine.get("inventory") or {}).get("blocks", ()):
                distance.setdefault(block["pc"], 64)
    # The main wait loop and selector recur around each race update.
    for pc in (RACE_SELECTOR, 0x80805C):
        distance[pc] = 0

    # Runs after an instruction barrier can lack their own block marker.
    # Use a nearby anchored block to rank these records for preloading.
    associations = {}
    for path in generated.glob("*.c"):
        pc = None
        for match in RECORD_SITE.finditer(path.read_text()):
            trace, block, name = match.groups()
            if trace or block:
                pc = int(trace or block, 16)
            elif name:
                if pc in distance:
                    associations[name] = min(associations.get(name, 65535), distance[pc])
            else:
                pc = None

    pool = sorted(_records(generated),
                  key=lambda record: (distance.get(record[2], associations.get(record[0], 65535)),
                                      record[2], record[0]))
    selected = []
    remaining = 64 * 1024
    for name, size, pc in pool:
        if (pc in distance or name in associations) and size <= remaining:
            selected.append(name.removeprefix("sr_compact_sequence_"))
            remaining -= size
    return selected
