"""astro's command surface: help levels, host forwarding of help.yaml entries, pickers (choices_from), status
with the stacks, rec fetch and clock. No network: subprocess, terminals and the robot are stubbed."""
import contextlib
import fcntl
import io
import os
from pathlib import Path
import pty
import select
import struct
import subprocess
import sys
import tempfile
import termios
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tools'))
os.environ['ASTRO_FIELD'] = 'off'

from astro import bagscan, cli, clock, config, fetch, remote, stacks, status  # noqa: E402

HELP = cli.help_module()
HOSTS = {'boat-main': {'user': 'crew', 'address': '10.0.0.2', 'ssh': True, 'container': '', 'workspace': '',
                       'via': '', 'roles': ['computer']},
         'station': {'user': 'op', 'address': '10.0.0.9', 'ssh': True, 'container': '', 'workspace': '',
                     'via': '', 'roles': ['operator']}}


class Robot:
    name, registry, hosts_kind = 'boat', 'devices.yaml', {}
    astro = {'home': 'computer'}

    def hosts(self):
        return HOSTS

    def data_root(self):
        return Path('/tmp/data')


@contextlib.contextmanager
def only(pkg):
    """dispatch sees only PKG's commands."""
    with mock.patch.object(cli, 'help_module', return_value=HELP), \
            mock.patch.object(HELP, 'discover', return_value=([pkg], [])):
        yield


def package(*commands):
    path = Path(tempfile.mkdtemp(), 'help.yaml')
    path.write_text(HELP.yaml.safe_dump({'package': 'p', 'commands': list(commands)}))
    return HELP.parse(path)


class Levels(unittest.TestCase):
    def test_core_by_default_all_adds_setup_and_a_search_sees_both(self):
        pkg = package({'name': 'drive', 'summary': 'go'}, {'name': 'overlay', 'level': 'setup', 'summary': 'build'})
        self.assertIn('drive', HELP.text([pkg]))
        self.assertNotIn('overlay', HELP.text([pkg]))
        self.assertIn('overlay', HELP.text([pkg], levels=HELP.LEVELS))
        self.assertIn('overlay', HELP.text([pkg], 'overlay'))
        with self.assertRaisesRegex(ValueError, 'level'):
            package({'name': 'x', 'level': 'expert'})

    def test_astro_help_lists_no_setup_command_and_no_removed_one(self):
        out = HELP.text(HELP.discover([HELP.OWN])[0])
        for gone in ('ps ', 'colcon build', 'whoami', 'fetch_bags', 'astro-clock', 'overlay', 'station take'):
            self.assertNotIn('  ' + gone, out)
        for kept in ('status', 'rec fetch', 'clock', 'profile'):
            self.assertIn('  ' + kept, out)


class HostForwarding(unittest.TestCase):
    ENTRY = {'name': 'thrusters free', 'run': 'ros2 run hw free', 'host': 'computer', 'params': []}

    def test_decision(self):
        robot = Robot()
        self.assertEqual(cli.entry_host(robot, self.ENTRY, False, 'station', False)[0], 'boat-main')
        self.assertEqual(cli.entry_host(robot, self.ENTRY, False, 'boat-main', False)[0], 'boat-main')  # its host shell
        self.assertIsNone(cli.entry_host(robot, self.ENTRY, False, 'boat-main', True))   # in its container
        self.assertIsNone(cli.entry_host(robot, self.ENTRY, True, 'station', False))     # --here
        self.assertIsNone(cli.entry_host(robot, dict(self.ENTRY, host=''), False, 'station', False))

    def test_dispatch_forwards_over_ssh_with_the_args(self):
        pkg = package(dict(self.ENTRY, params=[{'name': '--check', 'type': 'bool'}]))
        with only(pkg), \
                mock.patch.object(config, 'this_host', return_value='station'), \
                mock.patch.object(remote, 'in_container', return_value=False), \
                mock.patch('subprocess.call', return_value=0) as call, \
                contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(cli.dispatch(['thrusters', 'free', '--check'], cli.Session(Robot())), 0)
        argv = call.call_args[0][0]
        if argv[:2] == ['bash', '-c']:            # kept in a log through tee: the forwarded command is inside
            self.assertRegex(argv[2], r'ssh -o ConnectTimeout=8 .*crew@10\.0\.0\.2 ')
            self.assertIn('ros2 run hw free --check', argv[2])
        else:
            self.assertEqual((argv[:3], argv[-2]), (['ssh', '-o', 'ConnectTimeout=8'], 'crew@10.0.0.2'))
            self.assertIn("ros2 run hw free --check", argv[-1])
        self.assertIn('(on boat-main)', err.getvalue())

    def test_a_noun_alone_lists_its_subcommands(self):
        pkg = package({'name': 'thrusters test', 'summary': 'pulse'}, {'name': 'thrusters free', 'summary': 'free'})
        with only(pkg), mock.patch('subprocess.call') as call, contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.dispatch(['thrusters'], cli.Session()), 0)
        call.assert_not_called()
        self.assertIn('astro thrusters test', out.getvalue())
        self.assertIn('astro thrusters free', out.getvalue())


class Choices(unittest.TestCase):
    def test_parse_lines_with_and_without_a_description(self):
        self.assertEqual(HELP.parse_choices('a\tfirst one\nb\n\n  \nc\t\n'), [('a', 'first one'), ('b', ''), ('c', '')])
        self.assertEqual(HELP.run_choices("printf 'x\\ty\\nz\\n'"), [('x', 'y'), ('z', '')])

    def test_without_a_terminal_the_choices_are_printed_and_dispatch_exits_2(self):
        pkg = package({'name': 'device', 'run': 'echo ran', 'params': [
            {'name': 'part', 'choices_from': "printf 'camera\\tthe zed\\nlidar\\n'"}]})
        with only(pkg), mock.patch('subprocess.call') as call, \
                contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(cli.dispatch(['device'], cli.Session()), 2)
        call.assert_not_called()
        self.assertIn('camera', out.getvalue())
        self.assertIn('the zed', out.getvalue())

    def test_esc_in_the_picker_runs_nothing_and_exits_1_with_one_line(self):
        pkg = package({'name': 'device', 'run': 'echo ran', 'params': [
            {'name': 'part', 'description': 'The part.', 'choices_from': "printf 'camera\\tthe zed\\n'"}]})
        seen = {}

        def pick(title, options, current=None, free=False):
            seen['title'] = title
            return None                                   # Esc

        with only(pkg), mock.patch.object(HELP, 'pick', pick), mock.patch('subprocess.call') as call, \
                mock.patch('sys.stdin.isatty', return_value=True), mock.patch('sys.stdout.isatty', return_value=True), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(cli.dispatch(['device'], cli.Session()), 1)
        call.assert_not_called()
        self.assertEqual(seen['title'], 'Pick the part for astro device (The part.):')
        self.assertEqual(err.getvalue(), 'astro device: cancelled, nothing run\n')

    def test_a_given_value_needs_no_picker_and_a_picked_one_is_appended(self):
        entry = package({'name': 'device', 'params': [{'name': 'part', 'choices_from': 'echo camera'},
                                                      {'name': '--fast', 'type': 'bool'}]})['commands'][0]
        self.assertEqual(cli.fill(HELP, entry, ['lidar']), ['lidar'])
        self.assertEqual(cli.fill(HELP, entry, ['--fast'], pick=lambda title, options, **_: options[0][0]),
                         ['--fast', 'camera'])


    def test_typing_filters_by_any_case_word_in_the_value_or_its_about(self):
        options = [('thruster_fl', 'esc at main/12'), ('water_gun', 'switch at main/16'), ('Lights', 'pixel')]
        for text, want in (('', [0, 1, 2]), ('ESC', [0]), ('main', [0, 1]), ('light', [2]), ('gun main', [1]),
                           ('gun 12', []), ('ack', [])):
            with self.subTest(text=text):
                self.assertEqual(HELP.filtered(options, text), want)

    def test_the_line_picker_takes_a_number_a_name_a_filter_word_or_a_new_value(self):
        options = [('thruster_fl', 'esc'), ('thruster_fr', 'esc'), ('water_gun', 'switch')]
        rows = HELP.choice_rows(options)
        for typed, free, want in ((['2'], False, 'thruster_fr'), (['water_gun'], False, 'water_gun'),
                                  (['gun'], False, 'water_gun'), (['thr', '2'], False, 'thruster_fr'),
                                  (['nope', ''], False, None), (['horn'], True, 'horn'),
                                  (['thruster', '3'], True, 'thruster'), ([''], True, None)):
            with self.subTest(typed=typed, free=free), mock.patch('builtins.input', side_effect=typed):
                self.assertEqual(HELP.pick_lines('Pick:', options, rows, io.StringIO(), free), want)

    def test_a_choice_that_names_another_is_asked_after_it_with_its_value_and_kept_in_declared_order(self):
        entry = package({'name': 'pin set', 'run': 'echo', 'params': [
            {'name': 'name', 'choices_from': 'echo gun', 'free': 'a new name'},
            {'name': 'at', 'choices_from': "printf '%s\\n' {kind}/1 ${name}"},     # ${name}: the shell's
            {'name': 'kind', 'choices': ['an esc', 'switch']}]})['commands'][0]
        asked = []

        def pick(title, options, current=None, free=False):
            asked.append((title.split()[2], options, free))
            return options[0][0]

        self.assertEqual(cli.fill(HELP, entry, ['horn'], pick=pick), ['horn', 'an esc/1', 'an esc'])
        self.assertEqual(asked, [('kind', [('an esc', ''), ('switch', '')], False),
                                 ('at', [('an esc/1', '')], False)])
        self.assertEqual(cli.fill(HELP, entry, [], pick=pick)[0], 'gun')
        self.assertEqual(asked[2][2], True)                    # name: pick one or type a new one

    def test_neovim_keys_in_the_curses_picker(self):
        """The real curses picker on a pty (12 rows: 10 shown, half a page is 5) over c00..c29, free: it
        starts typing to filter, Esc is normal mode, i or / types again, Esc or q there cancels."""
        esc, enter = '\x1b', '\r'
        for keys, want in (([esc, 'G', enter], 'c29'), ([esc, 'G', 'g', 'g', enter], 'c00'),
                           ([esc, '\x04', '\x04', '\x15', enter], 'c05'), ([esc, '3', 'j', enter], 'c03'),
                           ([esc, '1', '2', 'G', 'k', enter], 'c10'),
                           (['\x0e', '\x0e', '\n', '\x0b', '\x0e', enter], 'c03'),          # ^n ^n ^j ^k ^n
                           (['1', esc, 'G', '/', '9', enter], 'c19'), (['gj', enter], 'gj'),
                           (['horn', esc, enter], 'horn'), ([esc, esc], None), (['c0', esc, 'q'], None)):
            with self.subTest(keys=keys):
                self.assertEqual(self.picked(keys), want)

    def picked(self, keys):
        out = Path(tempfile.mkdtemp(), 'picked')
        child = (f'import sys; sys.path.insert(0, {str(ROOT / "tools")!r}); from astro import cli; '
                 f'open({str(out)!r}, "w").write(repr(cli.help_module().pick("Pick:", '
                 f'[(f"c{{i:02}}", "") for i in range(30)], free=True)))')
        master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack('HHHH', 12, 60, 0, 0))
        proc = subprocess.Popen([sys.executable, '-c', child], stdin=slave, stdout=slave, stderr=slave,
                                env=dict(os.environ, TERM='xterm-256color'), start_new_session=True)
        os.close(slave)
        try:
            for key in [None] + keys + [None] * 30:    # then up to 3 s for it to end
                if key:
                    os.write(master, key.encode())
                end = time.time() + 0.1                   # apart, so Esc is not read as Alt with the next key
                while time.time() < end and proc.poll() is None:
                    if select.select([master], [], [], 0.02)[0]:
                        os.read(master, 65536)            # drain the screen so curses never blocks writing
                if proc.poll() is not None:
                    break
        except OSError:                                   # the child closed the terminal
            pass
        finally:
            proc.kill() if proc.poll() is None else None
            os.close(master)
        return eval(out.read_text()) if out.exists() else 'still open'


class StatusHasTheStacks(unittest.TestCase):
    def test_table_and_page(self):
        rows = [('drive', 'up', 'boat-main', '0:05:00', '/odom 20Hz', '/d/drive.log'),
                ('nav', 'down*', 'boat-main', '', '', '')]
        lines = stacks.table(rows)
        self.assertIn('* started outside astro', lines[-1])
        with mock.patch.object(config, 'have_ros', return_value=False):
            page = status.page(type('V', (), {'name': 'boat', 'data_root': lambda self: Path('/nonexistent')})(),
                               None, 'astro test still', stack_lines=lines)
        self.assertRegex(page.splitlines()[1], r'^stacks drive\s+up\s+boat-main\s+0:05:00\s+/odom 20Hz$')
        self.assertIn('next   astro test still', page)

    def test_forwarded_status_shows_the_stacks_from_here_first(self):
        robot = type('V', (Robot,), {'astro': {'home': 'computer', 'stacks': {'drive': {}}}})()
        with mock.patch.object(config, 'have_ros', return_value=False), \
                mock.patch.object(cli.Session, 'robot', new=robot), \
                mock.patch.object(stacks, 'rows', return_value=[('drive', 'up', 'boat-main', '', '', '')]), \
                mock.patch.object(cli, 'forward', return_value=(0, 'robot boat\n', 'boat-main')) as fwd, \
                contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(cli.main(['status']), 0)
        self.assertTrue(out.getvalue().startswith('stacks drive'))
        self.assertTrue(out.getvalue().endswith('robot boat\n'))       # home's page after, asked at the same time
        self.assertEqual(fwd.call_args[1], {'env': {'ASTRO_NO_STACKS': '1'}, 'capture': True})


def bag_tree(root):
    """A data root with astro's DATE/bags/NAME bags (one closed, one recording), an older top-level bag and a
    sessions/.../bag/00 one, and things that are not bags."""
    def put(rel, text='x'):
        path = Path(root, rel)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    meta = ('rosbag2_bagfile_information:\n  duration:\n    nanoseconds: 60000000000\n  starting_time:\n'
            '    nanoseconds_since_epoch: 1764000000000000000\n  topics_with_message_count:\n'
            '    - topic_metadata:\n        name: /a\n    - topic_metadata:\n        name: /b\n')
    put('2026-11-24/bags/101500-lake/metadata.yaml', meta)
    put('2026-11-24/bags/101500-lake/101500-lake_0.mcap', 'x' * 100)
    put('2026-11-24/bags/120000-dock/120000-dock_0.mcap', 'x' * 10)       # recording: no metadata.yaml yet
    put('2026-11-24/bags/120000-dock/metadata.yaml.tmp')
    put('2026-11-24/.rec.pid', '4242 /d/2026-11-24/bags/120000-dock')
    put('2026-11-24/log.txt')
    put('boat_20261018_165600/metadata.yaml', meta)
    put('boat_20261018_165600/boat_20261018_165600_0.mcap')
    put('sessions/20261025_tq/bag/00/metadata.yaml', meta)
    put('sessions/20261025_tq/logs/bag.log')
    put('INDEX.json')


class RecFetch(unittest.TestCase):
    def found(self, tmp, alive=lambda pid: pid == '4242'):
        return fetch.parse('boat-main', bagscan.lines(tmp, alive))

    def test_bag_dirs_found_in_every_layout_with_their_metadata(self):
        with tempfile.TemporaryDirectory() as tmp:
            bag_tree(tmp)
            found = self.found(tmp)
        self.assertEqual(found['root'], tmp)
        self.assertGreater(found['free'], 0)
        by = {b['rel']: b for b in found['bags']}
        self.assertEqual(sorted(by), ['2026-11-24/bags/101500-lake', '2026-11-24/bags/120000-dock',
                                      'boat_20261018_165600', 'sessions/20261025_tq/bag/00'])
        lake = by['2026-11-24/bags/101500-lake']
        self.assertEqual((lake['id'], lake['label'], lake['date']), ('2026-11-24/101500-lake', 'lake', '2026-11-24'))
        self.assertEqual((lake['size'] > 100, lake['topics'], lake['end'] - lake['start'], lake['open']),
                         (True, 2, 60.0, ''))
        old = by['boat_20261018_165600']
        self.assertEqual((old['id'], old['date']), ('boat_20261018_165600',
                                                    fetch.datetime.datetime.fromtimestamp(1764000000).strftime('%Y-%m-%d')))

    def test_an_open_segment_is_listed_as_recording_and_never_copied(self):
        with tempfile.TemporaryDirectory() as tmp:
            bag_tree(tmp)
            found = {'boat-main': self.found(tmp), 'station': {'host': 'station', 'root': '/s', 'free': 0, 'bags': []}}
            dead = self.found(tmp, alive=lambda pid: False)
        dock = next(b for b in found['boat-main']['bags'] if b['label'] == 'dock')
        self.assertEqual(dock['open'], 'recording')
        self.assertIn('no metadata.yaml', next(b for b in dead['bags'] if b['label'] == 'dock')['open'])
        self.assertEqual(fetch.state(dock, found['station']), 'recording')
        said = []
        self.assertNotIn(dock, fetch.plan([dock], found['station'], said.append))
        self.assertIn('still being written', said[0])

    def test_a_copy_with_the_same_path_and_size_is_already_there(self):
        with tempfile.TemporaryDirectory() as tmp:
            bag_tree(tmp)
            src = self.found(tmp)
        lake = next(b for b in src['bags'] if b['label'] == 'lake')
        dest = {'host': 'station', 'bags': [dict(lake, host='station')]}
        self.assertTrue(fetch.copied(lake, dest))
        self.assertEqual(fetch.state(lake, dest), 'copied')
        self.assertEqual(fetch.state(lake, {'host': 'station', 'bags': [dict(lake, size=lake['size'] - 1)]}), 'new')
        said = []
        self.assertEqual(fetch.plan([lake], dest, said.append), [])
        self.assertIn('already on station', said[0])

    def test_list_is_grouped_by_date_newest_first(self):
        with tempfile.TemporaryDirectory() as tmp:
            bag_tree(tmp)
            found = {'boat-main': self.found(tmp)}
        lines = fetch.table(fetch.rows(found), None)
        self.assertEqual(lines[0], '2026-11-24')
        self.assertRegex(lines[1], r'^  boat-main  \(no metadata\)\s+dock .* recording\s+2026-11-24/120000-dock$')
        self.assertIn(' 2 topics', lines[2])
        self.assertEqual(fetch.find(fetch.rows(found), 'lake')[0]['id'], '2026-11-24/101500-lake')

    def test_without_a_terminal_and_without_args_it_lists_and_exits_2(self):
        with tempfile.TemporaryDirectory() as tmp:
            bag_tree(tmp)
            found = {'here': fetch.parse('here', bagscan.lines(tmp + '/none')), 'boat-main': self.found(tmp)}
        with mock.patch.object(fetch, 'search', return_value=found), \
                mock.patch.object(config, 'this_host', return_value=''), \
                mock.patch.object(fetch, 'copy') as copy, \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(fetch.main(Robot(), [], pick=None, tty=False), 2)
            self.assertEqual(fetch.main(Robot(), ['--list'], pick=None, tty=False), 0)
            self.assertEqual(fetch.main(Robot(), ['--list', '--json'], pick=None, tty=False), 0)
        copy.assert_not_called()
        self.assertIn('copy with: astro rec fetch', out.getvalue())
        self.assertIn('"state": "recording"', out.getvalue())

    def test_rsync_argv_for_each_direction(self):
        src = {'host': 'boat-main', 'spec': HOSTS['boat-main'], 'root': '/d'}
        here = {'host': 'here', 'spec': None, 'root': '/here'}
        station = {'host': 'station', 'spec': HOSTS['station'], 'root': '/s/data'}
        rel = '2026-11-24/bags/101500-lake'
        pull = fetch.copy_argv(Robot(), src, here, rel)
        self.assertEqual(pull[:3], ['rsync', '-a', '--partial'])
        self.assertEqual(pull[-2:], [f'crew@10.0.0.2:/d/{rel}/', f'/here/{rel}/'])
        self.assertTrue(pull[pull.index('-e') + 1].startswith('ssh -o ConnectTimeout=8'))
        push = fetch.copy_argv(Robot(), here, station, rel, tty=True)
        self.assertIn('--info=progress2', push)
        self.assertEqual(push[push.index('--rsync-path') + 1], 'mkdir -p /s/data/2026-11-24/bags && rsync')
        self.assertEqual(push[-2:], [f'/here/{rel}/', f'op@10.0.0.9:/s/data/{rel}/'])
        both = fetch.copy_argv(Robot(), src, station, rel)
        self.assertEqual(both[:2], ['ssh', '-o'])
        self.assertIn('op@10.0.0.9', both)
        self.assertIn(f'crew@10.0.0.2:/d/{rel}/', both[-1])
        with self.assertRaisesRegex(config.Error, 'both this machine'):
            fetch.copy_argv(Robot(), here, here, rel)

    def test_a_copy_here_makes_the_parent_and_logs_one_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            bag_tree(tmp)
            src = self.found(tmp)
            here = fetch.parse('here', bagscan.lines(tmp + '/dest'))
            lake = next(b for b in src['bags'] if b['label'] == 'lake')
            robot = type('V', (Robot,), {'data_root': lambda self: Path(tmp, 'dest')})()
            with mock.patch.object(fetch.subprocess, 'call', return_value=0) as call, \
                    mock.patch.object(config, 'have_ros', return_value=False), \
                    contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(fetch.copy(robot, {'boat-main': src, 'here': here}, [lake], 'here', ''), 0)
            self.assertTrue(Path(tmp, 'dest', '2026-11-24', 'bags').is_dir())
            self.assertIn('fetch 1 bag', Path(tmp, 'dest', fetch.datetime.date.today().isoformat(), 'log.txt').read_text())
        self.assertEqual(call.call_args[0][0][-1], f'{tmp}/dest/2026-11-24/bags/101500-lake/')
        self.assertIn('[1/1] boat-main:2026-11-24/101500-lake', out.getvalue())

    def test_search_runs_bagscan_in_the_hosts_own_shell(self):
        argv = fetch.scan_argv(Robot(), 'boat-main', HOSTS['boat-main'])
        self.assertEqual(argv[argv.index('crew@10.0.0.2') - 1], 'BatchMode=yes')
        self.assertIn('python3 - ', argv[-1])
        self.assertIn('ROS_WS', argv[-1])
        err = fetch.parse('boat-main', ['astro-error\tno dev container running (start it on that host)'])
        self.assertEqual(err['error'], 'no dev container running (start it on that host)')


class Clock(unittest.TestCase):
    def test_offset_and_sources(self):
        lines = ['astro-clock 1700000000.500', 'astro-chrony',
                 'astro-src ^,?,10.0.0.9,0,6,0,-,0.0,0.0,0.0', 'astro-src ^,*,10.0.0.1,2,6,377,12,0,0,0']
        found = clock.parse(lines, {0: 1700000000.0})
        self.assertAlmostEqual(found['offset'], 0.5)
        self.assertEqual(clock.source_text(found['sources']), 'synced to 10.0.0.1')
        self.assertEqual(clock.source_text(found['sources'][:1]), 'NOT synced: 10.0.0.9 unreachable')
        self.assertEqual(clock.source_text([], chrony=False), 'no chronyc')
        self.assertEqual(clock.offset_text(-342 * 86400 - 3 * 3600 - 5), '-342 d 3 h')
        self.assertEqual(clock.offset_text(0.012), '+12 ms')

    def test_hosts_leave_this_machine_out_and_fix_only_robots(self):
        names = [n for n, _ in clock.hosts(Robot(), me='station')]
        self.assertEqual(names, ['boat-main'])
        self.assertFalse(clock.is_robot_host(HOSTS['station']))
        argv = remote.host_shell(Robot(), 'boat-main', HOSTS['boat-main'], clock.SET)
        self.assertNotIn('docker', ' '.join(argv))
        self.assertIn('sudo -n date -u -s', argv[-1])

    def test_fix_hands_the_time_to_boat_clock_and_never_sets_the_clock_beside_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            for name, text in (('sudo', '[ "$1" = -n ] && shift; exec "$@"'), ('date', f'[ "$1" != -u ] || touch {tmp}/date-set; echo 5'),
                               ('chronyc', f'[ "$1" != makestep ] || touch {tmp}/stepped'),
                               ('boat-clock', f'echo "$*" > {tmp}/asked; cat {tmp}/says')):
                Path(tmp, name).write_text(f'#!/bin/sh\n{text}\n')
                Path(tmp, name).chmod(0o755)
            for says, words in (('', 'set'), ('clock set by +90.000 s\n', 'clock set by +90.000 s'),
                                ('not set: ros2 bag record runs\n', 'not set: ros2 bag record runs')):
                Path(tmp, 'says').write_text(says)
                script = clock.SET.replace(clock.BOAT_CLOCK, f'{tmp}/boat-clock')
                out = subprocess.run(['bash', '-c', script], input='1700000000.5\n', text=True, capture_output=True,
                                     env={'PATH': f'{tmp}:/usr/bin:/bin'}).stdout.splitlines()
                found = clock.parse(out, dict.fromkeys(range(20), 0))
                self.assertEqual((found['fixed'], found['boat_clock']), ('boat-clock', words))
                self.assertEqual(Path(tmp, 'asked').read_text(), 'set 1700000000.5\n')
                self.assertFalse(Path(tmp, 'date-set').exists() or Path(tmp, 'stepped').exists())
                before = {**clock.parse(['astro-clock 910'], {0: 1000}), 'error': ''}
                with mock.patch.object(clock, 'measure', side_effect=lambda *a, fix=False: found if fix else before), \
                        mock.patch.object(clock, 'local_sync', return_value=''), contextlib.redirect_stdout(io.StringIO()) as printed:
                    code = clock.main(Robot(), 'station', fix=True)
                self.assertIn(f'boat-main: boat-clock: {words} (was -90.0 s)', printed.getvalue())
                self.assertEqual(code, int(words.startswith('not')))


if __name__ == '__main__':
    unittest.main()
