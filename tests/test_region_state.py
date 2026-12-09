"""Static plan matches alone cannot satisfy the execution tests."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
from check_region_state import measurements


class RegionCounts(unittest.TestCase):
    sample = 'region 80877b starts=3 nested=4\n80877b: 512 matched\n'

    def test_complete_sample(self):
        counts = measurements(self.sample, {'80877b': {}})
        self.assertEqual(counts['80877b']['nested'], 4)

    def test_incomplete_sample(self):
        for output in ('', self.sample.splitlines()[0], self.sample * 2,
                       self.sample.replace('nested=4', 'nested=0')):
            with self.subTest(output=output), self.assertRaises(ValueError):
                measurements(output, {'80877b': {}})
        with self.assertRaises(ValueError):
            measurements(self.sample, {'80877b': {}, '808e91': {}})


if __name__ == '__main__':
    unittest.main()
