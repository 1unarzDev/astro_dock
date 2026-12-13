"""astro snapshot/restore host scripts, run locally against a fake home (no docker, systemd or sudo)."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
from astro import snapshot  # noqa: E402


class SnapshotRoundTrip(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = Path(self.tmp.name)
        (t / 'bin').mkdir()
        for name, code in (('docker', 0), ('systemctl', 0), ('sudo', 1)):
            (t / 'bin' / name).write_text(f'#!/bin/sh\nexit {code}\n')
            (t / 'bin' / name).chmod(0o755)
        self.home = t / 'home'
        pkg = self.home / 'ws' / 'src' / 'pkg'
        pkg.mkdir(parents=True)
        (self.home / '.config' / 'team').mkdir(parents=True)
        (self.home / '.config' / 'team' / 'hardware.yaml').write_text('hw: 1\n')
        (pkg / 'f').write_text('a\n')
        (self.home / 'ws' / 'tools' / 'bin').mkdir(parents=True)
        (self.home / 'ws' / 'tools' / 'bin' / 'astro').write_text('#!/bin/sh\n')
        (self.home / 'ws' / 'tools' / 'bin' / 'astro').chmod(0o755)
        (self.home / 'ws' / 'bags').mkdir()
        (self.home / 'ws' / 'bags' / 'keep.mcap').write_text('bag')
        g = ['git', '-C', str(pkg), '-c', 'user.email=x', '-c', 'user.name=x']
        subprocess.run(['git', 'init', '-q', str(pkg)], check=True)
        subprocess.run(g + ['add', 'f'], check=True)
        subprocess.run(g + ['commit', '-qm', 'a'], check=True)
        self.env = dict(os.environ, HOME=str(self.home), PATH=f'{t / "bin"}:{os.environ["PATH"]}')

    def tearDown(self):
        self.tmp.cleanup()

    def bash(self, script, *args):
        return subprocess.run(['bash', '-c', script, '_', *map(str, args)], capture_output=True, text=True,
                              env=self.env)

    def test_take_then_restore(self):
        done = self.bash(snapshot.TAKE, 'ID1', snapshot.KEEP, 'old')
        self.assertEqual(done.returncode, 0, done.stderr)
        manifest = json.loads(done.stdout.split('MANIFEST ', 1)[1])
        self.assertEqual([r['path'] for r in manifest['repos']], ['./src/pkg'])
        ws = self.home / 'ws'
        (ws / 'src' / 'pkg' / 'f').write_text('changed\n')
        (ws / 'new').write_text('x')
        (self.home / '.config' / 'team' / 'hardware.yaml').write_text('hw: 2\n')
        dry = self.bash(snapshot.PUT, 'ID1', snapshot.KEEP, 1)
        self.assertIn('src/pkg/f', dry.stdout)
        self.assertEqual((ws / 'src' / 'pkg' / 'f').read_text(), 'changed\n')
        put = self.bash(snapshot.PUT, 'ID1', snapshot.KEEP, 0)
        self.assertEqual(put.returncode, 0, put.stderr)
        self.assertEqual((ws / 'src' / 'pkg' / 'f').read_text(), 'a\n')
        self.assertFalse((ws / 'new').exists())
        self.assertTrue((ws / 'bags' / 'keep.mcap').exists())        # bags are never touched
        self.assertEqual((self.home / '.config' / 'team' / 'hardware.yaml').read_text(), 'hw: 1\n')

    def test_restore_unknown_id(self):
        self.assertEqual(self.bash(snapshot.PUT, 'nope', snapshot.KEEP, 0).returncode, 3)


if __name__ == '__main__':
    unittest.main()
