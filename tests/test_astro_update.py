"""astro update on a scratch workspace of real git repositories (each cloned from its own bare origin, which then
gets a new commit): only a clean checkout on its default branch fast-forwards; every other state is skipped
with its reason and left as it was, and --dry-run moves nothing. The build is a stand-in that records."""
import contextlib
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tools'))
from astro import update  # noqa: E402

# name: (what is done to the clone, the line astro update prints for it)
STATES = {
    'clean': (None, 'updated'),
    'dirty': ('echo edit >> pkg/file.txt', 'skipped: local changes, 1 new commit waiting'),
    'diverged': ('git commit -qam mine --allow-empty', 'skipped: diverged (1 local commit, 1 new'),
    'detached': ('git checkout -q --detach', 'skipped: not on a branch (detached HEAD)'),
    'branch': ('git checkout -q -b feature --track origin/main', 'skipped: on feature, not its default branch main'),
    'unset': ('git branch -q --unset-upstream', 'skipped: no upstream for main'),
}


def sh(cwd, line):
    subprocess.run(['bash', '-c', line], cwd=cwd, check=True, capture_output=True,
                   env=dict(os.environ, GIT_AUTHOR_NAME='t', GIT_AUTHOR_EMAIL='t@t', GIT_COMMITTER_NAME='t',
                            GIT_COMMITTER_EMAIL='t@t', GIT_CONFIG_GLOBAL='/dev/null'))


def head(path):
    return subprocess.run(['git', '-C', str(path), 'rev-parse', 'HEAD'], capture_output=True, text=True).stdout


class Update(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.ws = self.tmp / 'ws'
        sh(self.tmp, 'git init -q --bare -b main ws.git && git clone -q ws.git ws 2>/dev/null')
        sh(self.ws, 'git commit -q --allow-empty -m ws && git push -q origin main')
        for name, (local, _) in STATES.items():
            origin, seed = self.tmp / f'{name}.git', self.tmp / f'seed-{name}'
            sh(self.tmp, f'git init -q --bare -b main {origin} && git clone -q {origin} {seed}')
            sh(seed, f'mkdir pkg && echo "<package><name>{name}_pkg</name></package>" > pkg/package.xml && '
                     'echo 1 > pkg/file.txt && git add -A && git commit -qm one && git push -q origin main')
            sh(self.tmp, f'git clone -q {origin} ws/src/{name}')
            sh(seed, 'echo 2 >> pkg/file.txt && git commit -qam two && git push -q origin main')
            if local:
                sh(self.ws / 'src' / name, local)
        self.addCleanup(subprocess.run, ['rm', '-rf', str(self.tmp)])

    def run_update(self, **kw):
        out, built = io.StringIO(), []
        with mock.patch.object(update.config, 'profiles_root', return_value=None), \
                mock.patch.object(update, 'build', lambda ws, names, dry: built.append(names) or 0), \
                mock.patch.dict(os.environ, {'GIT_CONFIG_GLOBAL': '/dev/null'}), contextlib.redirect_stdout(out):
            code = update.main(None, ws=self.ws, **kw)
        return code, out.getvalue(), built

    def test_only_a_clean_checkout_on_its_default_branch_moves(self):
        heads = {name: head(self.ws / 'src' / name) for name in STATES}
        code, out, built = self.run_update(dry_run=True)
        self.assertEqual(code, 1, out)
        self.assertIn('src/clean     would update', out)
        self.assertEqual({name: head(self.ws / 'src' / name) for name in STATES}, heads)   # dry run: nothing moved
        self.assertEqual(built, [['clean_pkg']])
        code, out, built = self.run_update()
        self.assertEqual(code, 1, out)
        for name, (_, line) in STATES.items():
            with self.subTest(name):
                self.assertIn(f'src/{name}', out)
                self.assertIn(line, [l for l in out.splitlines() if f'src/{name} ' in l][0])
                moved = head(self.ws / 'src' / name) != heads[name]
                self.assertEqual(moved, name == 'clean')
        self.assertIn('1 commit)', out)
        self.assertRegex(out, r'\n  ws +up to date\n')
        self.assertIn('edit', (self.ws / 'src/dirty/pkg/file.txt').read_text())     # local edits kept
        self.assertEqual(built, [['clean_pkg']])

    def test_all_clean_exits_zero_and_no_change_builds_nothing(self):
        for name in STATES:
            if name != 'clean':
                subprocess.run(['rm', '-rf', str(self.ws / 'src' / name)], check=True)
        code, out, built = self.run_update(no_build=True)
        self.assertEqual(code, 0, out)
        self.assertIn('build: skipped (--no-build)', out)
        self.assertEqual(built, [])
        code, out, built = self.run_update()
        self.assertEqual((code, built), (0, []), out)
        self.assertIn('src/clean  up to date', out)
        self.assertIn('build: nothing to rebuild', out)

    def test_the_profile_set_follows_its_remote_unless_pinned(self):
        path = self.ws / 'src' / 'clean'
        _, old = update.git(path, 'rev-parse', 'HEAD')
        sh(path, 'git checkout -q -b scratch && git commit -q --allow-empty -m gone && git checkout -q main')
        _, gone = update.git(path, 'rev-parse', 'scratch')
        _, new = update.git(self.tmp / 'clean.git', 'rev-parse', 'main')
        # case: (ASTRO_PROFILES_REF, how the checkout is left, state, where it ends, words in the line)
        cases = {
            'default branch': ('', 'git checkout -q --detach', 'updated', 'new', 'updated'),
            'branch ref': ('main', 'git checkout -q --detach', 'updated', 'new', 'updated'),
            'pin': (old, 'git checkout -q --detach', 'pinned', 'old', f'pinned to {old[:7]}'),
            'stale pin': (gone, ':', 'updated', 'new', f'ASTRO_PROFILES_REF={gone[:7]} is stale: the checkout is '
                                                       'on main, so it follows origin/main'),
        }
        for case, (ref, leave, state, end, words) in cases.items():
            with self.subTest(case):
                sh(path, f'git checkout -q main && git reset -q --hard {old} && {leave}')
                moved = update.step({'name': 'profiles', 'path': path, 'branch': None, 'ref': ref})
                self.assertEqual(moved['state'], state, moved['text'])
                self.assertIn(words, moved['text'])
                self.assertEqual(head(path).strip(), {'old': old, 'new': new}[end])
        sh(path, 'git checkout -q --detach')
        self.assertIn(f'skipped: at {new[:7]}, not its pin {old[:7]}',
                      update.step({'name': 'profiles', 'path': path, 'branch': None, 'ref': old})['text'])

if __name__ == '__main__':
    unittest.main()
