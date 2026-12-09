"""The HLE acceptance checker must reject disconnected partial matches."""
import sys
from pathlib import Path
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
from check_loop_regions import CASES, Graph, address24, declarations


def node(owner, pc, *successors):
    key = dict(Address=address24(pc), M=0, X=0)
    return dict(Owner=owner, Start=key, Last=key, PCs=[key['Address']], Next=list(successors))


class LoopContracts(unittest.TestCase):
    def setUp(self):
        # A -> B -> C. B can also skip C, so its early return alone
        # must not satisfy the required active path.
        nodes = [node(0, 0x8000), node(0, 0x8003, 0),
                 node(2, 0x8100, 3, 4), node(2, 0x8102),
                 node(2, 0x8104), node(2, 0x8107), node(6, 0x8200)]
        for idx in (3, 5, 6):
            nodes[idx]['Return'] = 'rts'
        for at, fragment, entry, resume in ((0, 0, 2, 1), (4, 1, 6, 5)):
            nodes[at]['Site'] = dict(Kind='jsr', Entry=entry, Target=nodes[entry]['Start'],
                                     Resumes=[dict(To=resume, Fragment=fragment)])
        self.loop = dict(Members=[0, 1], Calls=[dict(At=0, Fragment=0, Resume=1)])
        child = dict(Entry=2, Members=[2, 3, 4, 5], Returns=[3, 5],
                     Calls=[dict(At=4, Fragment=1, Resume=5)])
        nested = dict(Entry=6, Members=[6], Returns=[6])
        self.graph = Graph(dict(Version=1, Nodes=nodes, Fragments=[child, nested], Loops=[self.loop]))
        self.steps = [(0x8000, 0x8100, [(0x8104, 0x8200, [])])]

    def test_full_iteration(self):
        path = self.graph.walk(self.loop, 0, self.steps, True)
        self.assertEqual(path[-4:], ['8107', '8107 rts', '8003', 'back'])

    def test_early_return_does_not_cover_nested_work(self):
        self.graph.nodes[2]['Next'] = [3]
        with self.assertRaisesRegex(ValueError, 'no complete path'):
            self.graph.walk(self.loop, 0, self.steps, True)

    def test_wrong_return_kind(self):
        self.graph.nodes[6]['Return'] = 'rtl'
        with self.assertRaisesRegex(ValueError, 'wrong return contract'):
            self.graph.walk(self.loop, 0, self.steps, True)

    def test_foreign_resume(self):
        self.graph.nodes[1]['Owner'] = 2
        with self.assertRaisesRegex(ValueError, 'foreign resume'):
            self.graph.walk(self.loop, 0, self.steps, True)

    def test_cannot_stitch_two_laps(self):
        with self.assertRaisesRegex(ValueError, 'no complete path'):
            self.graph.walk(self.loop, 0, self.steps * 2, True)

    def test_contracts_still_correspond_to_race_hooks(self):
        hooks = declarations()
        for name, pc, *_ in CASES:
            self.assertEqual(hooks[address24(pc)], name)


if __name__ == '__main__':
    unittest.main()
