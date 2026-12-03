"""The example profile set's pin map, as astro exports it (TETHER_MAP), loads in tether: the board file is found
beside the fleet layer, which has no pins.yaml of its own. Skipped without tether (TETHER_DIR, else src/tether)."""
import os
from pathlib import Path
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
PROFILES = ROOT / 'tests' / 'data' / 'profiles'
TETHER = Path(os.environ.get('TETHER_DIR') or ROOT / 'src' / 'tether')


class TetherMap(unittest.TestCase):
    def test_the_example_vessel_map_loads(self):
        if not (TETHER / 'tether' / 'pinmap.py').is_file():
            self.skipTest(f'no tether at {TETHER}')
        meta = subprocess.run([sys.executable, '-I', str(ROOT / 'devices' / 'profile.py'), 'meta', str(PROFILES / 'a')],
                              capture_output=True, text=True, check=True, env={**os.environ, 'TETHER_MAP': ''})
        line = next(l for l in meta.stdout.splitlines() if 'TETHER_MAP=' in l)
        layers = line.split('TETHER_MAP=', 1)[1].strip("'")
        sys.path.insert(0, str(TETHER))
        try:
            from tether import pinmap
            pins = pinmap.load(layers)
        finally:
            sys.path.remove(str(TETHER))
        self.assertTrue(str(pins.boards['main'].file).endswith('fleet/boards/example-board.yaml'))
        self.assertEqual(pins.groups['drive'].power, 'drive_power')
        self.assertEqual(pins.pins['light'].timeout, 2.0)


if __name__ == '__main__':
    unittest.main()
