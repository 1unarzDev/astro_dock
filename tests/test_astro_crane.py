"""astro and crane: a help.yaml command run through the sim backend gets the sim robot's env (as astro sim does);
a missing crane is one line naming its install."""
import contextlib
import io
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tools'))

from astro import cli, remote  # noqa: E402


class FakeRobot:
    is_sim = False

    def __init__(self, name, domain, sim=None):
        self.name, self._domain, self.astro = name, domain, {'sim': sim} if sim else {}

    def domain(self):
        return self._domain

    def env(self):
        return {'ASTRO_ROBOT': self.name, 'ROS_DOMAIN_ID': str(self._domain)}


class CraneDispatch(unittest.TestCase):
    SIM = FakeRobot('sim', 101, '${CRANE_DIR:-~/crane_ml}/bin/crane sim')
    BOAT = FakeRobot('boat-a', 42)

    def env_for(self, run):
        """The env of RUN in a shell main already set up for this machine's robot (its env applied)."""
        with mock.patch.object(remote, 'sim_robot', return_value=self.SIM), \
                mock.patch.dict('os.environ', {'CRANE_DIR': '', **self.BOAT.env()}):
            return cli.dispatch_env({'name': 'x', 'run': run})

    def test_sim_backend_commands_get_the_sim_robots_env_and_others_this_machines(self):
        for run in ('${CRANE_DIR:-$HOME/crane_ml}/bin/crane sim up', '~/crane_ml/bin/crane sim list'):
            self.assertEqual(self.env_for(run)['ROS_DOMAIN_ID'], '101', run)
        for run in ('${CRANE_DIR:-$HOME/crane_ml}/bin/crane doctor', '~/crane_ml/bin/crane simulate', 'ros2 topic list'):
            self.assertEqual(self.env_for(run)['ROS_DOMAIN_ID'], '42', run)

    def test_a_missing_crane_names_its_install(self):
        err = io.StringIO()
        with mock.patch.object(cli, 'help_module') as module, contextlib.redirect_stderr(err), \
                mock.patch.object(cli.shutil, 'which', return_value=None):
            module.return_value.discover.return_value = ([], [])
            self.assertEqual(cli.dispatch(['crane', 'sim', 'up'], cli.Session(self.BOAT)), 2)
        self.assertIn('crane is not installed here', err.getvalue())
        self.assertIn('install.sh', err.getvalue())
        with mock.patch.object(remote, 'sim', side_effect=FileNotFoundError(2, 'No such file', '/x/bin/crane')), \
                mock.patch.object(cli, 'load_robot', return_value=(self.BOAT, None)), contextlib.redirect_stderr(err):
            code = cli.main(['sim', 'up'])
        self.assertEqual(code, 2)
        self.assertIn('the sim backend is not installed (/x/bin/crane)', err.getvalue())


if __name__ == '__main__':
    unittest.main()


class ReleaseCraneTest(unittest.TestCase):
    """A release install (crane on PATH, no checkout) runs the same sim profile as a checkout."""

    def test_backend_falls_back_to_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = Path(tmp, 'bin')
            bin_dir.mkdir()
            crane = bin_dir / 'crane'
            crane.write_text('#!/bin/sh\n')
            crane.chmod(0o755)
            env = {'PATH': str(bin_dir), 'CRANE_DIR': str(Path(tmp, 'no_checkout')), 'HOME': tmp}
            words = remote.backend_words('${CRANE_DIR:-~/crane_ml}/bin/crane sim', env)
            self.assertEqual(words, [str(crane), 'sim'])
            checkout = Path(tmp, 'crane_ml', 'bin')     # a checkout's launcher wins when it is there
            checkout.mkdir(parents=True)
            (checkout / 'crane').write_text('#!/bin/sh\n')
            env['CRANE_DIR'] = str(checkout.parent)
            self.assertEqual(remote.backend_words('${CRANE_DIR}/bin/crane sim', env), [str(checkout / 'crane'), 'sim'])
