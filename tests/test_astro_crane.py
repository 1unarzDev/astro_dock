"""astro and crane: a help.yaml command run through the sim backend gets the sim robot's env (as astro sim does);
a missing crane is one line naming its install."""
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
    SIM = FakeRobot('sim', 101, 'crane sim')
    BOAT = FakeRobot('boat-a', 42)

    def env_for(self, run):
        """The env of RUN in a shell main already set up for this machine's robot (its env applied)."""
        with mock.patch.object(remote, 'sim_robot', return_value=self.SIM), \
                mock.patch.dict('os.environ', self.BOAT.env()):
            return cli.dispatch_env({'name': 'x', 'run': run})

    def test_sim_backend_commands_get_the_sim_robots_env_and_others_this_machines(self):
        for run in ('crane sim up', 'crane sim list'):
            self.assertEqual(self.env_for(run)['ROS_DOMAIN_ID'], '101', run)
        for run in ('crane doctor', 'crane simulate', 'ros2 topic list'):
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
        err = io.StringIO()                  # in the dev container: crane is on the computer, say so
        with mock.patch.object(remote, 'sim', side_effect=FileNotFoundError(2, 'No such file', 'crane')), \
                mock.patch.object(remote, 'in_container', return_value=True), \
                mock.patch.object(cli, 'load_robot', return_value=(self.BOAT, None)), contextlib.redirect_stderr(err):
            self.assertEqual(cli.main(['sim', 'restart', 'nav']), 2)
        self.assertIn('runs on the computer, not in this container', err.getvalue())


if __name__ == '__main__':
    unittest.main()


class ReleaseCraneTest(unittest.TestCase):
    """crane on PATH (a checkout's link or a release, install.sh's ~/.local/bin/crane) runs the sim profile."""

    def test_backend_is_found_on_path_else_in_local_bin(self):
        with tempfile.TemporaryDirectory() as tmp:
            local = Path(tmp, '.local', 'bin')
            local.mkdir(parents=True)
            crane = local / 'crane'
            crane.write_text('#!/bin/sh\n')
            crane.chmod(0o755)
            with mock.patch.dict('os.environ', {'HOME': tmp}):
                self.assertEqual(remote.backend_words('crane sim', {'PATH': '/nonexistent'}), [str(crane), 'sim'])
                # an old profile's checkout launcher that is gone: the crane found the same way
                self.assertEqual(remote.backend_words('${CRANE_DIR:-~/crane_ml}/bin/crane sim', {'PATH': ''}),
                                 [str(crane), 'sim'])
                other = Path(tmp, 'path')
                other.mkdir()
                (other / 'crane').write_text('#!/bin/sh\n')
                (other / 'crane').chmod(0o755)
                self.assertEqual(remote.backend_words('crane sim', {'PATH': str(other)}), ['crane', 'sim'])
                env = cli.dispatch_env()
                self.assertIn(str(local), env['PATH'].split(os.pathsep))

    def test_a_profile_env_value_names_workspace_paths(self):
        from astro import config
        robot = mock.Mock(spec=config.Robot)
        robot.astro = {'env': {'CRANE_STACKS': '$ROS_WS/src/team_pkg/config/crane', 'X': '${ROS_WS}/a'}}
        robot.name, robot.network, robot.network_env, robot.registry, robot.is_sim = 'sim', {}, '', '', False
        robot.domain.return_value, robot.dirs = None, []
        robot.data_root.return_value = '/tmp'
        with mock.patch.dict('os.environ', {'ROS_WS': '/ws'}), mock.patch.object(config.profile, 'pin_map',
                                                                                 return_value=''):
            env = config.Robot.env(robot)
        self.assertEqual((env['CRANE_STACKS'], env['X']), ('/ws/src/team_pkg/config/crane', '/ws/a'))
