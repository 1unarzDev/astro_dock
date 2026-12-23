"""Where astro runs a command: outside ROS, the home verbs run on the profile's astro.home (`astro on HOME
astro ...`), the host ones here and the rest in this computer's dev container. No network: subprocess, docker
and the robot are stubbed."""
import datetime
import io
import os
from pathlib import Path
import shlex
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tools'))
os.environ['ASTRO_FIELD'] = 'off'

from astro import cli, config, remote, stacks  # noqa: E402
from astro.engine import log  # noqa: E402


def setUpModule():
    # These tests stub ssh and docker: which machine runs them must not matter (on a registry host its own
    # commands would run locally instead).
    patch = mock.patch.object(config, 'this_host', return_value='')
    patch.start()
    unittest.addModuleCleanup(patch.stop)


class FakeRobot:
    name = 'boat'
    registry = 'devices.yaml'
    hosts_kind = {}

    def __init__(self, home='computer', ssh=True):
        self.astro = {'home': home} if home else {}
        self.ssh = ssh

    def hosts(self):
        return {'boat-main': {'user': 'crew', 'address': '10.0.0.2', 'ssh': self.ssh, 'container': 'dev1',
                              'workspace': '', 'via': '', 'roles': ['computer']},
                'boat-cam': {'user': 'crew', 'address': '10.0.0.3', 'ssh': True, 'container': '',
                             'workspace': '', 'via': '', 'roles': ['camera']}}

    is_sim = False

    def env(self):
        return {'ASTRO_ROBOT': self.name}

    def domain(self):
        return 42

    def state(self):
        return Path('/tmp/state.yaml')

    def data_root(self):
        return Path('/tmp/data')


class Placement(unittest.TestCase):
    """A command's help.yaml place: says where it runs when typed on a computer without ROS (cli.where)."""

    def test_the_rule(self):
        for place, here, ros, contained, home, spot in (
                ('home', False, False, False, 'computer', 'home'),
                ('home', True, False, False, 'computer', 'container'),     # --here: not on home
                ('home', False, False, False, '', 'container'),            # the profile names no home
                ('home', False, True, True, 'computer', 'here'),
                ('host', False, False, False, 'computer', 'here'),
                ('', False, False, False, 'computer', 'container'),
                ('', False, False, True, '', 'here')):                     # already in a container
            with self.subTest(place=place, here=here, ros=ros, contained=contained, home=home):
                self.assertEqual(cli.where(place, here, ros, contained, home), spot)

    def test_the_registry_places_each_command(self):
        with tempfile.TemporaryDirectory() as tmp:
            team = Path(tmp, 'help.yaml')
            team.write_text('package: team\ncommands:\n  - {name: tool}\n'
                            '  - {name: viewer, place: home}\n  - {name: arm, host: computer}\n')
            robot = mock.Mock(astro={'help': [{'file': str(team), 'place': 'host'}, '~/absent.yaml']})
            paths, placed = cli.help_files(robot)       # astro.help: a tool installed here runs here
            self.assertEqual(paths[0], str(team))
            with mock.patch.object(cli.helping, 'PLACED', placed):
                packages, errors = cli.helping.discover([cli.helping.OWN, team])
        self.assertEqual(errors, [])
        for argv, place in ((['help'], 'host'), (['start'], 'host'), (['env', 'sim'], 'host'),
                            (['sim', 'anything'], 'host'), (['rec', 'fetch'], 'host'), (['profile', 'sync'], 'host'),
                            (['rec', 'start', 'lean'], 'home'), (['mark', 'wind'], 'home'), (['status'], 'home'),
                            (['up', 'drive'], 'host'), (['logs', 'nav'], 'host'), (['sync'], 'host'), (['clock'], 'host'),
                            (['use', 'sim'], ''), (['rviz2'], ''), (['overlay', 'x'], ''), (['nothing'], ''),
                            (['tool', 'x'], 'host'), (['viewer'], 'home'), (['arm'], 'host')):
            with self.subTest(argv=argv):
                self.assertEqual(cli.helping.placement(packages, argv), place)
        commands = {c['name']: c for p in packages for c in p['commands']}
        with mock.patch.object(cli.helping, 'MOVED', True):    # the browser leaves the placing to astro
            self.assertEqual(cli.helping.invocation(commands['rviz2'], {}), 'astro rviz2')
            self.assertEqual(cli.helping.invocation(commands['profile'], {}), '$ROS_WS/hw.sh whoami')


    def test_a_pickers_choices_run_where_the_command_runs(self):
        line = 'ros2 node list'
        for moved, place, host, inside in ((False, '', '', False), (True, 'host', '', False), (True, '', '', True),
                                           (True, '', 'computer', True)):    # forwarded: it needs ROS too
            command = {'host': host, 'place': place, 'run': 'tool'}
            with self.subTest(moved=moved, place=place, host=host), mock.patch.object(cli.helping, 'MOVED', moved), \
                    mock.patch.object(config, 'dev_container', return_value='abc123'), \
                    mock.patch.object(remote, 'container_cwd', return_value=''), \
                    mock.patch.object(cli, 'dispatch_env', return_value={'ASTRO_ROBOT': 'sim'}):
                argv, _ = cli.choices_run(command, line)
                self.assertEqual(argv[-3:], ['bash', '-c', line])
                self.assertEqual(argv[:2] == ['docker', 'exec'], inside)
                self.assertEqual('ASTRO_ROBOT=sim' in argv, inside)

    def test_the_help_text_lists_a_forwarded_commands_choices_from_the_container(self):
        with tempfile.TemporaryDirectory() as tmp:
            team = Path(tmp, 'help.yaml')
            team.write_text('package: team\ncommands:\n  - {name: bringup, host: computer, params: '
                            '[{name: layers, choices_from: lister --list, list: true}]}\n')
            command = cli.helping.parse(team)['commands'][0]
        inside = lambda container, argv, env, tty=None: ['printf', 'drive\\tthe thrusters\\n']   # the container's answer
        with mock.patch.object(cli.helping, 'MOVED', True), mock.patch.object(cli.helping, 'CHOICES_RUN', cli.choices_run), \
                mock.patch.object(config, 'dev_container', return_value='abc123'), \
                mock.patch.object(remote, 'container_words', side_effect=inside), \
                mock.patch.object(cli, 'dispatch_env', return_value={}):
            page = '\n'.join(cli.helping.details(command, width=100))
        self.assertRegex(page, r'drive +the thrusters')
        self.assertNotIn('no choices here', page)


class Main(unittest.TestCase):
    def run_main(self, argv, robot, ros=False, env=None, contained=True):
        with mock.patch.object(config, 'have_ros', return_value=ros), \
                mock.patch.object(remote, 'in_container', return_value=contained), \
                mock.patch.object(cli, 'load_robot', return_value=(robot, None)), \
                mock.patch.object(cli, 'forward', return_value=0) as fwd, \
                mock.patch.dict(os.environ, env or {}), \
                mock.patch('sys.stdout', new=io.StringIO()), mock.patch('sys.stderr', new=io.StringIO()) as err:
            code = cli.main(argv)
        return code, fwd, err.getvalue()

    def test_forwards_the_same_args(self):
        code, fwd, _ = self.run_main(['rec', 'start', 'lean', 'lake'], FakeRobot())
        self.assertEqual(code, 0)
        fwd.assert_called_once()
        self.assertEqual(fwd.call_args[0][1:], ('computer', ['rec', 'start', 'lean', 'lake']))

    def test_here_flag_is_stripped_and_runs_here(self):
        with mock.patch.object(cli, 'cmd_log', return_value=0) as local:
            code, fwd, _ = self.run_main(['log', '--here', '-n', '3'], FakeRobot())
        fwd.assert_not_called()
        self.assertEqual(local.call_args[0][1].n, 3)
        self.assertEqual(code, 0)

    def test_astro_here_env_runs_here(self):
        with mock.patch.object(cli, 'cmd_log', return_value=0) as local:
            self.run_main(['log'], FakeRobot(), env={'ASTRO_HERE': '1'})
        local.assert_called_once()

    def test_with_ros_runs_here(self):
        with mock.patch.object(cli, 'cmd_log', return_value=0) as local:
            _, fwd, _ = self.run_main(['log'], FakeRobot(), ros=True)
        fwd.assert_not_called()
        local.assert_called_once()

    def test_home_missing_keeps_the_needs_ros_error(self):
        code, fwd, err = self.run_main(['rec', 'start'], FakeRobot(home=None))
        fwd.assert_not_called()
        self.assertEqual(code, 1)
        self.assertIn('needs ROS', err)
        self.assertIn('astro.home', err)

    def test_without_ros_or_a_container_astro_runs_again_in_the_dev_container(self):
        with mock.patch.object(remote, 'into_container', return_value=(['docker', 'exec'], 0)) as into, \
                mock.patch.object(cli.os, 'execvp') as execvp:
            self.run_main(['rviz2'], FakeRobot(), contained=False)
            self.run_main(['--robot', 'sim', 'mark', 'wind'], FakeRobot(home=None), contained=False)
        self.assertEqual([c[0][0] for c in into.call_args_list], [['rviz2'], ['mark', 'wind']])
        self.assertEqual([c[0][1]['ASTRO_ROBOT'] for c in into.call_args_list], ['boat', 'sim'])
        execvp.assert_called_with('docker', ['docker', 'exec'])

    def test_local_verb_with_home_does_not_forward(self):
        with mock.patch.object(cli.field, 'show', return_value=0) as show:
            _, fwd, _ = self.run_main(['show'], FakeRobot())
        fwd.assert_not_called()
        show.assert_called_once()


class Argv(unittest.TestCase):
    def test_ssh_home_runs_astro_in_its_container(self):
        host, argv, env = remote.home_words(FakeRobot(), 'computer', ['mark', 'wind', "it's up"], False)
        self.assertEqual(host, 'boat-main')
        self.assertIsNone(env)
        self.assertEqual((argv[:3], argv[-2]), (['ssh', '-o', 'ConnectTimeout=8'], 'crew@10.0.0.2'))
        self.assertNotIn('-t', argv)
        inner = shlex.split(argv[-1])
        self.assertEqual(inner[:3], ['docker', 'exec', '-i'])
        self.assertEqual(inner[-3:-1], ['bash', '-c'])
        self.assertEqual(shlex.split(inner[-1]), ['ASTRO_HERE=1', 'ASTRO_ROBOT=boat', 'astro', 'mark', 'wind', "it's up"])

    def test_tty_and_host_name(self):
        host, argv, _ = remote.home_words(FakeRobot(), 'boat-main', ['test', 'still'], True)
        self.assertEqual(host, 'boat-main')
        self.assertIn('-t', argv)
        self.assertIn('docker exec -it', argv[-1])

    def test_local_home_execs_into_its_container(self):
        _, argv, _ = remote.home_words(FakeRobot(ssh=False), 'computer', ['status'], False)
        self.assertEqual(argv[:3], ['docker', 'exec', '-i'])
        self.assertIn('ASTRO_ROBOT=boat', argv)
        self.assertEqual(argv[-4:], ['dev1', 'bash', '-c', 'ASTRO_HERE=1 ASTRO_ROBOT=boat astro status'])

    def test_into_the_dev_container_keeps_each_word_and_the_directory(self):
        with mock.patch.object(config, 'dev_container', return_value='abc123'), \
                mock.patch.object(remote, 'container_cwd', return_value='/ws/src'):
            argv, code = remote.into_container(['mark', "it's up"], {'ASTRO_ROBOT': 'boat'}, tty=True)
        self.assertEqual((code, argv[:3]), (0, ['docker', 'exec', '-it']))
        self.assertEqual(argv[3:5], ['-w', '/ws/src'])
        self.assertIn('ASTRO_ROBOT=boat', argv)
        self.assertEqual(argv[argv.index('abc123'):], ['abc123', 'bash', '-c', 'exec astro "$@"', 'astro', 'mark',
                                                       "it's up"])
        with mock.patch.object(config, 'dev_container', return_value=''), \
                mock.patch('sys.stderr', new=io.StringIO()) as err:
            self.assertEqual(remote.into_container(['log'], {}), (None, 1))
        self.assertIn('astro start', err.getvalue())

    def test_unknown_home_is_an_error(self):
        with self.assertRaises(config.Error):
            remote.home_words(FakeRobot(), 'nowhere', ['status'], False)


class Forward(unittest.TestCase):
    def call(self, args, tty=False, code=0):
        with mock.patch.object(remote, 'home_words', return_value=('boat-main', ['ssh', 'x'], None)) as words, \
                mock.patch.object(cli.subprocess, 'Popen') as popen, \
                mock.patch.object(cli.subprocess, 'call', return_value=code) as call, \
                mock.patch.object(remote, 'replay_marks', return_value=(0, 0)) as replay, \
                mock.patch('sys.stdout', new=io.StringIO()) as out, mock.patch('sys.stderr', new=io.StringIO()) as err:
            result = cli.forward(FakeRobot(), 'computer', args, tty)
        self.replay = replay
        return result, words, popen, call, out.getvalue(), err.getvalue()

    def test_mark_is_backgrounded_with_its_time_and_no_tty(self):
        code, words, popen, call, _, err = self.call(['mark', 'wind', 'up'], tty=True)
        self.assertEqual(code, 0)
        call.assert_not_called()
        words.assert_not_called()
        argv = popen.call_args[0][0]
        self.assertEqual(argv[1:3], ['-c', cli.DELIVER])
        self.assertEqual(argv[4], 'computer')
        self.assertRegex(argv[5], r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d[+-]\d\d:\d\d$')
        self.assertEqual(argv[6:], ['wind', 'up'])
        self.assertTrue(popen.call_args[1]['start_new_session'])
        self.assertIn('(on boat-main)', err)

    def test_test_run_prints_the_link_reminder(self):
        _, words, _, call, out, _ = self.call(['test', 'still'], tty=True)
        call.assert_called_once()
        self.assertTrue(words.call_args[0][3])
        self.assertIn('running on boat-main; if the link drops the test continues', out)

    def test_test_list_has_no_reminder(self):
        _, _, _, _, out, _ = self.call(['test', 'list'])
        self.assertNotIn('link drops', out)

    def test_pending_marks_go_after_a_successful_command_only(self):
        self.call(['log'])
        self.replay.assert_called_once()
        self.call(['log'], code=255)
        self.replay.assert_not_called()


class PendingMarks(unittest.TestCase):
    """A forwarded mark whose ssh fails is kept locally and sent later with its original time."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = mock.patch.dict(os.environ, {'XDG_STATE_HOME': self.tmp.name})
        self.env.start()
        self.robot = FakeRobot()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def run_with(self, codes, fn, *args):
        codes = list(codes)
        sent = []

        def fake_run(argv, **kwargs):
            sent.append(shlex.split(shlex.split(argv[-1])[-1]))
            self.assertEqual(kwargs['timeout'], remote.MARK_TIMEOUT)
            return mock.Mock(returncode=codes.pop(0))
        with mock.patch.object(remote.subprocess, 'run', side_effect=fake_run), \
                mock.patch('sys.stderr', new=io.StringIO()) as err:
            result = fn(*args)
        return result, sent, err.getvalue()

    def pending(self):
        path = remote.pending_path(self.robot)
        return path.read_text().splitlines() if path.exists() else None

    def test_failed_mark_is_kept_with_one_line(self):
        at = '2026-11-24T14:02:03-06:00'
        code, sent, err = self.run_with([255], remote.deliver_mark, self.robot, 'computer', at, ['wind', "it's up"])
        self.assertEqual(code, 1)
        self.assertEqual(sent, [['ASTRO_HERE=1', 'ASTRO_ROBOT=boat', 'astro', 'mark', '--at', at, 'wind', "it's up"]])
        self.assertEqual(self.pending(), [f"{at}\twind it's up"])
        self.assertEqual(len(err.strip().splitlines()), 1)
        self.assertIn('not reachable; kept in', err)

    def test_replay_keeps_order_and_times_and_stops_at_a_failure(self):
        for at, text in (('2026-11-24T14:00:00-06:00', 'one'), ('2026-11-24T14:01:00-06:00', 'two words'),
                         ('2026-11-24T14:02:00-06:00', 'three')):
            remote.queue_mark(self.robot, at, text)
        (sent, left), argvs, err = self.run_with([0, 255], remote.replay_marks, self.robot, 'computer')
        self.assertEqual((sent, left), (1, 2))
        self.assertEqual(argvs[0][3:], ['mark', '--at', '2026-11-24T14:00:00-06:00', 'one'])
        self.assertEqual(argvs[1][3:], ['mark', '--at', '2026-11-24T14:01:00-06:00', 'two', 'words'])
        self.assertEqual(self.pending(), ['2026-11-24T14:01:00-06:00\ttwo words', '2026-11-24T14:02:00-06:00\tthree'])
        self.assertIn('2 still pending', err)
        (sent, left), _, _ = self.run_with([0, 0], remote.replay_marks, self.robot, 'computer')
        self.assertEqual((sent, left), (2, 0))
        self.assertIsNone(self.pending())

    def test_a_delivered_mark_sends_the_pending_ones(self):
        remote.queue_mark(self.robot, '2026-11-24T13:00:00-06:00', 'old')
        code, sent, _ = self.run_with([0, 0], remote.deliver_mark, self.robot, 'computer',
                                      '2026-11-24T14:00:00-06:00', ['new'])
        self.assertEqual(code, 0)
        self.assertEqual([s[-1] for s in sent], ['new', 'old'])
        self.assertIsNone(self.pending())

    def test_nothing_pending_runs_nothing(self):
        (sent, left), argvs, _ = self.run_with([], remote.replay_marks, self.robot, 'computer')
        self.assertEqual(((sent, left), argvs), ((0, 0), []))

    def test_mark_at_writes_the_original_time_and_day(self):
        when = remote.mark_time('2026-11-23T23:59:58')
        root = Path(self.tmp.name) / 'data'
        with mock.patch('sys.stdout', new=io.StringIO()):
            log.write(root, 'mark', 'late', when=when)
        self.assertEqual((root / '2026-11-23/log.txt').read_text(), '23:59:58  mark    late\n')
        self.assertEqual(remote.mark_time('2026-11-24T20:00:00+00:00'),
                         datetime.datetime(2026, 11, 24, 20, tzinfo=datetime.timezone.utc).astimezone().replace(tzinfo=None))


class FieldHome(unittest.TestCase):
    def test_sync_and_show_fetch_only_from_an_ssh_home(self):
        with mock.patch.object(config, 'have_ros', return_value=False):
            self.assertEqual(cli.field_home(FakeRobot(), False), 'computer')
            self.assertIsNone(cli.field_home(FakeRobot(ssh=False), False))     # this machine's container
            self.assertIsNone(cli.field_home(FakeRobot(), True))
            self.assertIsNone(cli.field_home(FakeRobot(home=None), False))
        with mock.patch.object(config, 'have_ros', return_value=True):
            self.assertIsNone(cli.field_home(FakeRobot(), False))


if __name__ == '__main__':
    unittest.main()


class HereWords(unittest.TestCase):
    """A host shell on a registry host runs that host's commands in its own container, never ssh to itself."""

    def test_this_host_execs_locally_and_another_host_uses_ssh(self):
        robot = mock.Mock(astro={}, env=lambda: {'ROS_DOMAIN_ID': '42'})
        spec = {'ssh': True, 'container': 'devbox', 'address': '10.0.0.5', 'user': 'crew', 'via': None, 'roles': []}
        with mock.patch.object(config, 'this_host', return_value='computer'), \
                mock.patch.object(remote, 'in_container', return_value=False):
            argv, _ = remote.words(robot, 'computer', spec, 'astro status')
            self.assertEqual(argv[:2], ['docker', 'exec'])
            self.assertIn('devbox', argv)
            self.assertNotIn('ssh', argv)
            with mock.patch.object(remote, 'ssh_command', return_value=['ssh', 'other']) as ssh:
                self.assertEqual(remote.words(robot, 'other', spec, 'astro status')[0], ['ssh', 'other'])
                ssh.assert_called_once()

    def test_logs_skip_the_ros_shell_setup_in_the_container_and_from_the_host(self):
        """astro logs needs no ROS: BASH_ENV (seconds of shell setup on a Jetson) is off wherever it runs."""
        robot = mock.Mock(astro={'stacks': {'nav': {'host': 'pc', 'run': 'true', 'ready': ['/odom']}}},
                          env=lambda: {'ROS_DOMAIN_ID': '7'}, state_raw=lambda: '')
        robot.name = 'a'
        robot.hosts.return_value = {'pc': {'ssh': True, 'container': 'devbox', 'address': '10.0.0.5', 'user': '',
                                           'via': '', 'roles': []}}
        for inside in (True, False):
            with self.subTest(inside=inside), mock.patch.object(remote, 'in_container', return_value=inside), \
                    mock.patch.object(remote, 'is_here', return_value=True), \
                    mock.patch.dict(os.environ, {'BASH_ENV': '/ws/dev.bashrc'}), \
                    mock.patch.object(stacks.subprocess, 'call', return_value=0) as call:
                self.assertEqual(stacks.logs(robot, 'nav', follow=False), 0)
            argv, env = call.call_args[0][0], call.call_args[1]['env']
            self.assertIn('exec tail -n 40', argv[-1])
            if inside:                                     # no docker CLI in the container: right here
                self.assertEqual(argv[:2], ['bash', '-c'])
                self.assertNotIn('BASH_ENV', env)
                self.assertEqual(env['ROS_DOMAIN_ID'], '7')
            else:
                self.assertEqual(argv[:2], ['docker', 'exec'])
                self.assertIn('BASH_ENV=', argv)

    def test_on_the_host_itself_on_runs_there_without_ssh(self):
        """`astro on HOST kill -TERM PID`, as down prints it, typed on HOST: a computer has no ssh key to itself."""
        spec = {'ssh': True, 'container': 'astro_dev', 'address': '10.0.0.2', 'user': 'u', 'via': '', 'roles': []}
        robot = mock.Mock(astro={}, env=lambda: {}, hosts_kind={}, hosts=lambda: {'boat-main': spec})
        for me, first in (('boat-main', 'docker'), ('laptop', 'ssh')):
            with self.subTest(me=me), mock.patch.object(remote, '_members', return_value=[]), \
                    mock.patch.object(remote.config, 'this_host', return_value=me), \
                    mock.patch.object(remote, 'in_container', return_value=False), \
                    mock.patch.object(remote.subprocess, 'call', return_value=0) as call:
                self.assertEqual(remote.on(robot, 'boat-main', ['kill', '-TERM', '12']), 0)
            argv = call.call_args[0][0]
            self.assertEqual(argv[0], first)
            self.assertIn('kill -TERM 12', argv[-1])

    def test_a_host_placed_stack_on_a_local_robot_execs_into_its_container(self):
        """astro up/down/logs stay on a host without ROS; the sim's stacks still reach its own container."""
        robot = mock.Mock(astro={}, env=lambda: {'ROS_DOMAIN_ID': '101'})
        robot.name = 'sim'
        robot.hosts.return_value = {'localhost': {'ssh': False, 'container': 'sim_up_ros', 'address': '127.0.0.1',
                                                  'user': '', 'via': '', 'roles': []}}
        with mock.patch.object(remote, 'in_container', return_value=False), \
                mock.patch.object(stacks.subprocess, 'run',
                                  return_value=stacks.subprocess.CompletedProcess([], 0, 'astro-ok\n', '')) as run:
            stacks.run_on(robot, mock.Mock(host='localhost'), 'echo astro-ok')
        argv = run.call_args[0][0]
        self.assertEqual(argv[:2], ['docker', 'exec'])
        self.assertEqual(argv[argv.index('sim_up_ros'):], ['sim_up_ros', 'bash', '-c', 'echo astro-ok'])
        self.assertNotIn('ssh', argv)
