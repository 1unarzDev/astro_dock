"""astro update checks out a workspace submodule a clone without --recurse-submodules left empty."""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
from astro import update  # noqa: E402


def git(path, *args):
    subprocess.run(['git', '-C', str(path), '-c', 'user.email=t@t', '-c', 'user.name=t',
                    '-c', 'protocol.file.allow=always', *args], check=True, capture_output=True)


class MissingSubmodules(unittest.TestCase):
    def test_a_never_cloned_submodule_is_found_and_its_packages_named(self):
        with tempfile.TemporaryDirectory() as tmp:
            dep, ws = Path(tmp, 'dep'), Path(tmp, 'ws')
            dep.mkdir()
            git(dep, 'init', '-q')
            (dep / 'package.xml').write_text('<package><name>dep_pkg</name></package>')
            git(dep, 'add', '.')
            git(dep, 'commit', '-qm', 'dep')
            ws.mkdir()
            git(ws, 'init', '-q')
            git(ws, 'submodule', 'add', '-q', str(dep), 'src/dep')
            git(ws, 'commit', '-qm', 'ws')
            clone = Path(tmp, 'clone')
            subprocess.run(['git', 'clone', '-q', str(ws), str(clone)], check=True)
            self.assertEqual(update.missing_submodules(clone), ['src/dep'])
            self.assertEqual(update.missing_submodules(ws), [])
            self.assertEqual(update.package_names(ws / 'src' / 'dep'), ['dep_pkg'])


if __name__ == '__main__':
    unittest.main()
