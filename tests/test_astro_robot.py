"""The robot selector: which robot a command is for, the environment astro applies for it and the domain guard.
A temporary profile set: a boat on domain 30, a loopback sim on 101."""
import contextlib
import io
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tools'))

from astro import cli, config  # noqa: E402


class Selector(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        (self.root / 'fleet').mkdir()
        (self.root / 'fleet' / 'profile.yaml').write_text('{}\n')
        for name, subnet, domain in (('boat', '10.0.0.0/24', 30), ('sim', '127.0.0.0/8', 101)):
            (self.root / name).mkdir()
            (self.root / name / 'network.env').write_text(f'LAN_SUBNET={subnet}\nROS_DOMAIN_ID={domain}\n')
            (self.root / name / 'profile.yaml').write_text(
                f'extends: fleet\nkind: robot\nnetwork_env: network.env\nastro: {{data: {self.root / "data"}}}\n')
        env = {'ASTRO_PROFILES': str(self.root), 'HW_HOSTNAME': 'x', 'HW_SYSFS_NET': '/nonexistent',
               'HW_ADDRS': '10.0.0.5/24'}                     # an unlisted laptop on the boat's LAN: the boat
        patch = mock.patch.dict(os.environ, env)
        patch.start()
        self.addCleanup(patch.stop)
        for var in ('ASTRO_ROBOT', 'ASTRO_VESSEL', 'ASTRO_PROFILE_DIR', 'ROS_DOMAIN_ID', 'ASTRO_SIM_INSTANCE'):
            os.environ.pop(var, None)

    def main(self, argv, **env):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(argv)
            robot = os.environ.get('ASTRO_ROBOT')
        return code, out.getvalue(), err.getvalue(), robot

    def test_precedence(self):
        for argv, env, want in ((['env'], {}, 'boat'),                                   # this machine's
                                (['env'], {'ASTRO_VESSEL': 'sim'}, 'sim'),               # the old name
                                (['env'], {'ASTRO_ROBOT': 'sim', 'ASTRO_VESSEL': 'boat'}, 'sim'),
                                (['--robot', 'boat', 'env'], {'ASTRO_ROBOT': 'sim'}, 'boat'),
                                (['--robot=sim', 'env'], {'ASTRO_ROBOT': 'boat'}, 'sim'),
                                (['env', 'sim'], {'ASTRO_ROBOT': 'boat'}, 'sim')):
            with self.subTest(argv=argv, env=env):
                code, out, err, robot = self.main(argv, **env)
                self.assertEqual((code, robot), (0, want), err)
                self.assertIn(f'export ASTRO_ROBOT={want}\n', out)
                self.assertEqual(err.count('ASTRO_VESSEL is deprecated'), 1 if 'ASTRO_ROBOT' not in env
                                 and 'ASTRO_VESSEL' in env else 0)

    def test_env_is_what_astro_applies_to_itself(self):
        code, out, _, _ = self.main(['env', 'sim'])
        self.assertEqual(code, 0)
        for line in ('ASTRO_ROBOT=sim', 'ROS_DOMAIN_ID=101', 'ROS_AUTOMATIC_DISCOVERY_RANGE=LOCALHOST',
                     f'ASTRO_NETWORK_ENV={self.root / "sim" / "network.env"}'):
            self.assertIn(f'export {line}\n', out)

    def test_a_shell_on_another_robots_domain_is_refused(self):
        sim = config.Robot('sim')
        for shell, refused in (('30', True), ('101', False), ('5', False), (None, False)):
            with self.subTest(shell=shell):
                environ = {} if shell is None else {'ROS_DOMAIN_ID': shell}
                if refused:
                    with self.assertRaisesRegex(config.Error, r'domain 30, robot boat.*astro use sim'):
                        config.guard(sim, environ)
                else:
                    config.guard(sim, environ)
        code, _, err, _ = self.main(['--robot', 'sim', 'log'], ROS_DOMAIN_ID='30')
        self.assertEqual(code, 1)
        self.assertIn('astro use sim', err)
        self.assertEqual(self.main(['env', 'sim'], ROS_DOMAIN_ID='30')[0], 0)      # env and use never refuse


if __name__ == '__main__':
    unittest.main()
