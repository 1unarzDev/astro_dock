import contextlib
import importlib.util
import io
import itertools
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('astro_help', ROOT / 'tools' / 'astro' / 'help.py')
astro_help = importlib.util.module_from_spec(spec)
spec.loader.exec_module(astro_help)

HW_ENV = dict(os.environ, ASTRO_SECRETS='/nonexistent',
              ASTRO_PROFILES=str(ROOT / 'tests/data/profiles'), ASTRO_VESSEL='a')   # the fixture fleet
LAUNCH = {'name': 'robot.launch', 'run': 'ros2 launch pkg robot.launch.py',
          'params': [{'name': 'sim', 'type': 'bool', 'default': True}]}


def command(**fields):
    package = Path(tempfile.mkdtemp(), 'help.yaml')
    package.write_text(astro_help.yaml.safe_dump({'package': 'p', 'commands': [fields]}))
    return astro_help.parse(package)['commands'][0]


class DiscoveryTest(unittest.TestCase):
    def test_order_dedupe_and_broken_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws, share = Path(tmp, 'ws'), Path(tmp, 'opt', 'share')
            files = {ws / 'src/repo/help.yaml': 'package: alpha\ncommands: [{name: from_source}]',
                     ws / 'src/repo/beta/help.yaml': 'package: beta\n',
                     ws / 'src/bad/help.yaml': 'package: [unclosed',
                     ws / 'src/repo/build/x/help.yaml': 'package: never\n',
                     share / 'alpha/help.yaml': 'package: alpha\ncommands: [{name: from_share}]',
                     share / 'gamma/help.yaml': 'commands: []'}
            for path, body in files.items():
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(body)
            paths = list(astro_help.candidates(ws, [str(share.parent)]))
            packages, errors = astro_help.discover(paths)
        self.assertEqual(paths[0], astro_help.OWN)
        self.assertEqual([p['package'] for p in packages], ['astro', 'alpha', 'beta'])
        self.assertEqual(packages[1]['commands'][0]['name'], 'from_source')
        self.assertEqual(len(errors), 2)  # the unclosed list and the nameless package
        self.assertTrue(all(e.startswith('help: ') for e in errors))

    def test_malformed_shapes_are_skipped(self):
        bodies = ['package: p\ncommands: 5', 'package: p\ncommands: [{name: c, params: 5}]',
                  'package: p\ncommands: [{name: c, examples: 5}]']
        with tempfile.TemporaryDirectory() as tmp:
            paths = [Path(tmp, f'{i}.yaml') for i in range(len(bodies))]
            for path, body in zip(paths, bodies):
                path.write_text(body)
            packages, errors = astro_help.discover(paths + [astro_help.OWN])
        self.assertEqual([p['package'] for p in packages], ['astro'])
        self.assertEqual(len(errors), 3)

    def test_workspace_falls_back_like_dev_bashrc(self):
        with mock.patch.dict(astro_help.os.environ, {'ROS_WS': '/ws'}):
            self.assertEqual(astro_help.workspace(), '/ws')
        with mock.patch.dict(astro_help.os.environ):
            astro_help.os.environ.pop('ROS_WS', None)
            self.assertEqual(astro_help.workspace(), str(ROOT.resolve()))

    def test_own_help_parses(self):
        package = astro_help.parse(astro_help.OWN)
        self.assertIn('astro-ros-install', [c['name'] for c in package['commands']])


class BuilderTest(unittest.TestCase):
    def test_forms_are_inferred(self):
        forms = [p['form'] for p in command(name='c', params=[
            {'name': '--yes', 'type': 'bool'}, {'name': '--window'}, {'name': 'target'}])['params']]
        self.assertEqual(forms, ['switch', 'option', 'positional'])
        self.assertEqual(command(**LAUNCH)['params'][0]['form'], 'launch')

    def test_defaults_omitted_values_quoted(self):
        trial = command(name='check', run='boat_trial check', params=[
            {'name': '--window', 'type': 'float', 'default': 5.0},
            {'name': '--only', 'type': 'list'},
            {'name': '--lint', 'type': 'bool'},
            {'name': 'note', 'required': False}])
        self.assertEqual(astro_help.build(trial, {}), 'boat_trial check')
        self.assertEqual(astro_help.build(trial, {'--window': '5.0', '--only': 'gps lidar',
                                                  '--lint': True, 'note': "it's"}),
                         "boat_trial check --only gps lidar --lint 'it'\"'\"'s'")

    def test_launch_values_and_required_placeholders(self):
        launch = command(**LAUNCH)
        self.assertEqual(astro_help.build(launch, {'sim': False}),
                         'ros2 launch pkg robot.launch.py sim:=false')
        self.assertEqual(astro_help.build(launch, {'sim': 'True'}), 'ros2 launch pkg robot.launch.py')
        install = command(name='astro-ros-install', params=[{'name': 'names', 'type': 'list'}])
        self.assertEqual(astro_help.build(install, {}), 'astro-ros-install <names>')
        self.assertEqual(astro_help.missing(install, {}), ['names'])
        self.assertEqual(astro_help.missing(install, {'names': 'htop'}), [])
        task = command(name='task', run='ros2 launch p task.launch.py', params=[{'name': 'task', 'required': True}])
        self.assertEqual(astro_help.build(task, {}), 'ros2 launch p task.launch.py task:=<task>')

    def test_switch_defaulting_on_turns_off(self):
        check = command(name='c', params=[{'name': '--color', 'type': 'bool', 'default': True},
                                          {'name': '--lint', 'type': 'bool'}])
        self.assertEqual(astro_help.build(check, {'--color': True, '--lint': True}), 'c --lint')
        self.assertEqual(astro_help.build(check, {'--color': False}), 'c --no-color')

    def test_unbalanced_quote_is_reported(self):
        install = command(name='i', params=[{'name': 'names', 'type': 'list'}])
        with self.assertRaisesRegex(ValueError, 'unbalanced quote'):
            astro_help.build(install, {'names': "a 'b"})

    def test_list_usage_and_form_placeholders(self):
        mosfet = command(name='mosfet', params=[
            {'name': 'file', 'type': 'path'}, {'name': '--seconds', 'type': 'float'},
            {'name': 'side', 'choices': ['a', 'b']}, {'name': 'port', 'default': 'auto'},
            {'name': '--check', 'type': 'bool'}, {'name': 'names', 'type': 'list', 'required': False}])
        self.assertEqual(astro_help.synopsis(mosfet), '<file> [--seconds N] {a|b} [port] [--check] [names...]')
        self.assertEqual(astro_help.build(mosfet, {'file': 'x', 'side': 'a', 'port': 'auto'}), 'mosfet x a')
        port, seconds, file = (next(p for p in mosfet['params'] if p['name'] == n) for n in ('port', '--seconds', 'file'))
        side, check = (next(p for p in mosfet['params'] if p['name'] == n) for n in ('side', '--check'))
        self.assertEqual(astro_help.placeholder(port, '/dev/ttyACM0'), 'auto: /dev/ttyACM0')
        self.assertEqual(astro_help.placeholder(port), 'auto (finds it)')
        self.assertEqual(astro_help.placeholder(seconds), 'not set')
        self.assertEqual(astro_help.placeholder(file), 'required \u2014 type it')
        self.assertEqual(astro_help.placeholder(side), 'required \u2014 pick one')
        self.assertEqual(astro_help.placeholder(dict(seconds, default=0.5)), 'default: 0.5')
        self.assertEqual(astro_help.value_text(check), '[ ] off')
        self.assertEqual(astro_help.value_text(check, True, True), '[x] on')
        self.assertEqual(astro_help.value_text(seconds, '2', True), '2')
        self.assertEqual([astro_help.type_text(p) for p in mosfet['params']],
                         ['file', 'number', 'one of a/b', 'text', 'on/off', 'text, several'])
        self.assertEqual(astro_help.field_hint(side, focused=True), 'Enter to change')
        self.assertEqual(astro_help.choice_rows([('a', 'one'), ('bb', '')], current='a'),
                         [('a (current)', 'one'), ('bb'.ljust(11), '')])
        self.assertRegex(astro_help.text([astro_help.parse(astro_help.OWN)], 'rec fetch'), r'\n  \[?bags\.\.\.')

    def test_text_lists_and_details(self):
        packages = [astro_help.parse(astro_help.OWN)]
        overview = astro_help.text(packages)
        self.assertIn('astro · ', overview)
        self.assertNotIn('$ ', overview)
        detail = astro_help.text(packages, 'apt', more=True)
        self.assertIn('$ astro-ros-install <names>', detail)
        self.assertNotIn('ros_env', detail)
        self.assertIn('No command matches', astro_help.text(packages, 'zzz'))


class GroupingTest(unittest.TestCase):
    """The list: a noun's children are exactly the entries named NOUN + space; groups are findable."""

    @staticmethod
    def browser(packages):
        browser = astro_help.Browser.__new__(astro_help.Browser)        # no terminal: the list logic only
        browser.packages, browser.levels, browser.word = packages, ('core',), ''
        browser.row, browser.here, browser.top, browser.collapsed, browser.counts = None, None, 0, set(), {}
        return browser

    @staticmethod
    def package(name, *commands):
        return {'package': name, 'summary': '', 'commands': [
            {'name': c, 'summary': '', 'level': 'core'} for c in commands]}

    def test_children_are_the_names_under_the_noun(self):
        names = ['profile', 'profile env', 'profile show', 'hot', 'device status', 'device verify', 'rec start']
        rows = astro_help.tree([{'name': n} for n in names])
        self.assertEqual([(c and c['name'], d, label) for c, d, label in rows],
                         [('profile', 0, 'profile'), ('profile env', 1, 'env'), ('profile show', 1, 'show'),
                          ('hot', 0, 'hot'), (None, 0, 'device'), ('device status', 1, 'status'),
                          ('device verify', 1, 'verify'), ('rec start', 0, 'rec start')])

    def test_group_index_tab_fold_and_filter_by_group(self):
        browser = self.browser([self.package('astro', 'help', 'hot', 'profile', 'profile env'),
                                self.package('team_hw', 'drive', 'thrusters', 'thrusters mix'),
                                self.package('team_nav', 'task')])
        rows = browser.rows()
        self.assertEqual([r[3] for r in rows if r[2] == -3], ['astro', 'team_hw', 'team_nav'])
        self.assertEqual(browser.selected(rows)[1]['name'], 'help')       # starts on the first command
        browser.next_group(1)
        self.assertEqual(browser.selected(browser.rows()), (browser.packages[1], None))
        browser.next_group(-1)
        self.assertEqual(browser.selected(browser.rows())[0]['package'], 'astro')
        browser.collapsed.add('team_hw')
        self.assertFalse([r for r in browser.rows() if r[1] and r[1]['name'] == 'drive'])
        browser.row = 1                                                  # the index row of team_hw
        browser.go_group(browser.selected(browser.rows())[0])
        self.assertNotIn('team_hw', browser.collapsed)
        self.assertEqual(browser.selected(browser.rows())[0]['package'], 'team_hw')
        for word, want in (('team', {'drive', 'thrusters', 'thrusters mix', 'task'}),
                           ('thrusters', {'thrusters', 'thrusters mix'})):
            browser.word = word
            self.assertEqual({r[1]['name'] for r in browser.rows() if r[1]}, want)


def run(*args, **env):
    return subprocess.run(['/bin/bash', *args], cwd=ROOT, env=dict(HW_ENV, **env), stdin=subprocess.DEVNULL,
                          capture_output=True, text=True, timeout=60)


def dispatched():
    """The commands hw.sh's top-level case handles, besides its own help, and those it runs before it (no profiles)."""
    text = (ROOT / 'hw.sh').read_text()
    body = re.search(r'^case \$\{1:-\} in\n(.*?)^esac', text, re.M | re.S).group(1)
    arms = re.findall(r'^    ([^\s()]+)\)', body, re.M) + re.findall(r'^if \[\[ \$\{1:-\} =~ \^\(([\w|]+)\)\$', text, re.M)
    return {name for arm in arms for name in arm.split('|')} - {"''", '-h', '--help', 'help'}


class HelpCoverageTest(unittest.TestCase):
    """hw.sh's usage, each command's --help and astro-help.yaml name exactly what the scripts handle."""

    def test_hw_usage_matches_dispatch(self):
        usage = run('hw.sh', '--help')
        self.assertEqual(usage.returncode, 0, usage.stderr)
        self.assertEqual(run('hw.sh', 'help').stdout, usage.stdout)
        listed = set(re.findall(r'^ {7}hw\.sh (\S+)', usage.stdout, re.M))
        self.assertEqual(listed, dispatched())
        for name in sorted(listed):
            with self.subTest(command=name):
                own = run('hw.sh', name, '--help')
                self.assertEqual(own.returncode, 0, own.stderr)
                self.assertTrue(own.stdout.startswith('Usage: hw.sh ' + name), own.stdout)

    def test_astro_help_names_every_hw_command_and_no_other(self):
        """Every hw.sh command is an astro verb (run: $ROS_WS/hw.sh CMD); device VERB covers KIND VERB."""
        runs = [c['run'] for c in astro_help.parse(astro_help.OWN)['commands']]
        named = {r.split()[1] for r in runs if r.startswith('$ROS_WS/hw.sh ')}
        self.assertEqual(named, dispatched())
        self.assertIn('$ROS_WS/hw.sh device status', runs)


class ConventionTest(unittest.TestCase):
    """Every help.yaml in the workspace: a noun's actions are entries of their own (rec start, rec stop),
    never a param, and a noun lists all of them."""

    def test_no_subcommand_params_and_every_noun_lists_its_entries(self):
        packages = workspace_packages(self)
        for package in packages:
            names = [c['name'] for c in package['commands']]
            for command in package['commands']:
                for param in command['params']:
                    self.assertNotIn(param['name'].lstrip('-'), ('command', 'verb', 'action', 'subcommand'),
                                     f'{package["package"]}: {command["name"]}: make each action an entry')
            rows, path = astro_help.tree(package['commands']), []
            for i, (cmd, depth, label) in enumerate(rows):
                path[depth:] = [label]
                prefix = ' '.join(path)
                under = [c['name'] for c, d, _ in itertools.takewhile(lambda r: r[1] > depth, rows[i + 1:]) if c]
                subs = [n for n in names if n.startswith(prefix + ' ')]
                self.assertEqual(sorted(under), sorted(subs), f'{package["package"]}: {prefix}')

    def test_every_net_script_is_listed_and_answers_help(self):
        runs = {c['run'] for c in astro_help.parse(astro_help.OWN)['commands']}
        for script in sorted((ROOT / 'net').glob('*.sh')):
            name = script.relative_to(ROOT).as_posix()
            with self.subTest(script=name):
                self.assertIn('$ROS_WS/' + name, runs)
                out = run(name, '--help', PATH='/nonexistent')   # a missing guard installs nothing
                self.assertEqual(out.returncode, 0, out.stderr)
                self.assertTrue(out.stdout.startswith('Usage: ' + name), out.stdout)


def workspace_packages(test):
    """Every help.yaml in the workspace; skipped where only astro's own is here (the team's ROS repos under src/ are
    separate checkouts: CI clones astro_dock alone)."""
    packages, _ = astro_help.discover(list(astro_help.candidates(prefixes=[])))
    if len(packages) <= 1:
        test.skipTest('no workspace repos with a help.yaml here (src/ is not checked out)')
    return packages


class EntryQualityTest(unittest.TestCase):
    """Every workspace help.yaml: no duplicate entries, and the core ones never leave a field to bare typing."""

    def packages(self):
        return workspace_packages(self)

    def test_no_two_entries_of_a_level_run_the_same_command(self):
        seen = {}
        for package in self.packages():
            for command in package['commands']:
                key = (command['level'], command['run'])
                self.assertNotIn(key, seen, f'{package["package"]}: {command["name"]} duplicates {seen.get(key)}')
                seen[key] = f'{package["package"]}: {command["name"]}'

    def test_core_params_say_what_they_are_and_free_text_says_why(self):
        for package in self.packages():
            for command in (c for c in package['commands'] if c['level'] == 'core'):
                for param in command['params']:
                    where = f'{package["package"]}: {command["name"]} {param["name"]}'
                    text = str(param.get('description') or '')
                    picked = param.get('choices') or param.get('choices_from')
                    self.assertGreaterEqual(len(text.split()), 8, f'{where}: say what it is ({text!r})')
                    if param['type'] != 'bool' and not picked:
                        self.assertIn('e.g.', text, f'{where}: give an example value')
                    if param['type'] == 'str' and not picked:
                        self.assertTrue(param.get('free'), f'{where}: give choices/choices_from, or free: why typed')

    def test_details_close_the_full_entry_and_never_the_list(self):
        cmd = command(name='x', summary='Plain words.', details='topics.effort and config/x.yaml')
        package = {'package': 'p', 'summary': '', 'commands': [cmd], 'path': ''}
        self.assertEqual(astro_help.details(cmd)[-1], '    topics.effort and config/x.yaml')
        self.assertNotIn('topics.effort', astro_help.text([package]))
        self.assertNotIn('topics.effort', astro_help.text([package], exact=('p', 'x')))      # only with --more
        self.assertIn('topics.effort', astro_help.text([package], exact=('p', 'x'), more=True))

    def test_needs_and_conflicts_are_lists_shown_in_details(self):
        cmd = command(name='x', needs=['nav', 'drive+controller'], conflicts=[{'drive': 'it holds the pins'}])
        self.assertEqual(cmd['needs'], ['nav', 'drive+controller'])
        self.assertIn('starts first if down: nav, drive+controller; stops first if up: drive (--here skips this)',
                      '\n'.join(astro_help.details(cmd, width=200)))

    def test_a_listed_param_shows_its_choices_on_the_details_page(self):
        lister = "printf 'alpha\\tthe first part\\nbeta\\tthe second part\\n'"
        listed = command(name='x', params=[{'name': 'only', 'choices_from': lister, 'list': True}])
        page = '\n'.join(astro_help.details(listed))
        self.assertRegex(page, r'alpha +the first part') and self.assertRegex(page, r'beta +the second part')
        picked = command(name='x', params=[{'name': 'only', 'choices_from': lister}])   # no list: picker only
        self.assertNotIn('the first part', '\n'.join(astro_help.details(picked)))
        broken = command(name='x', params=[{'name': 'only', 'choices_from': 'false', 'list': True}])
        self.assertIn('(false: no choices here)', '\n'.join(astro_help.details(broken)))
        where = lambda cmd, line: (['printf', 'zeta\\tlisted where x runs\\n'], None)   # astro: its container
        with mock.patch.object(astro_help, 'CHOICES_RUN', where):
            self.assertIn('zeta', '\n'.join(astro_help.details(listed)))

    def test_auto_detection_runs_in_the_background_and_fills_the_form_when_done(self):
        browser = object.__new__(astro_help.Browser)
        browser.detected, browser.pending, browser.g, browser.values = {}, set(), astro_help.ASCII, {}
        port = {'name': 'port', 'default': 'auto', 'type': 'str', 'form': 'positional',
                'choices_from': "sleep 0.5; printf '/dev/ttyACM0\\n'"}
        cmd, package = {'name': 'x', 'params': [port]}, {'package': 'p'}
        started = time.monotonic()
        browser.detect(package, cmd)
        self.assertLess(time.monotonic() - started, 0.2)   # never waits for the command
        self.assertEqual(browser.value_text(package, cmd, port, {}), 'auto: detecting…')
        for _ in range(50):
            if not browser.pending:
                break
            time.sleep(0.05)
        self.assertEqual(browser.value_text(package, cmd, port, {}), 'auto: /dev/ttyACM0')

    def test_needs_show_the_command_each_stack_runs_on_text_pages_only(self):
        cmd = command(name='x', needs=['loc', 'drive+controller'])
        found = {'stacks': {'loc': 'on boat: ros2 launch pkg loc.launch.py', 'drive': 'on boat: ros2 launch hw '
                            'drive.launch.py  (not default)'}, 'options': {'controller': 'drive: controller:=true'}}
        with mock.patch.dict(astro_help.STACK_RUNS, found, clear=True):
            page = '\n'.join(astro_help.details(cmd, width=200))
            self.assertIn('loc: on boat: ros2 launch pkg loc.launch.py', page)
            self.assertIn('drive+controller: on boat: ros2 launch hw drive.launch.py controller:=true', page)
            self.assertNotIn('ros2 launch', astro_help.stacks_note(cmd))    # the browser's form never looks them up


class HelpWidth(unittest.TestCase):
    """No help line is wider than the width: the terminal's columns, 80 when piped."""

    def test_every_line_fits(self):
        packages = astro_help.discover([astro_help.OWN])[0]
        for columns in ('40', '60', '100', '200', None):
            with self.subTest(columns=columns), mock.patch.dict(os.environ, {'COLUMNS': columns or ''}), \
                    contextlib.redirect_stdout(io.StringIO()):          # piped: no terminal
                width = astro_help.text_width()
                self.assertEqual(width, int(columns or 80))
                page = astro_help.text(packages, levels=astro_help.LEVELS) + astro_help.text(packages, 'rec')
                page += '\n'.join(astro_help.columns([('astro thrusters free', '', 'x ' * 90)], width))
                widest = max(len(re.sub(r'\033\[[0-9;]*m', '', line)) for line in page.splitlines())
                self.assertLessEqual(widest, width)

    def test_search_is_by_word_and_a_miss_exits_1(self):
        packages = astro_help.discover([astro_help.OWN])[0]
        self.assertIn('rec start', astro_help.text(packages, 'rec'))
        self.assertNotIn('rec start', astro_help.text(packages, 're'))             # a part of a word is no match
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(astro_help.main(['nomatch']), 1)
        self.assertIn('No command matches', out.getvalue())


class PersonFirstTest(unittest.TestCase):
    """The overview is one line per command with no flags, grouped by the day plan; a page leads with what the
    command is for and whether it moves the robot, the common options one line each, everything with --more."""

    STAGES = [{'name': 'bring up', 'run': 'astro up', 'then': 'astro status', 'also': ['astro down', 'astro nosuch']},
              {'name': 'record', 'run': 'astro rec start field --x 1', 'also': ['astro down', 'astro mark']},
              {'name': 'wrap up', 'run': 'astro rec stop', 'then': 'astro down', 'also': []}]

    def packages(self):
        return [astro_help.parse(astro_help.OWN)]

    def test_overview_has_no_flags_and_one_line_per_command(self):
        packages = self.packages()
        for stages in ([], self.STAGES):
            with self.subTest(plan=bool(stages)):
                page = astro_help.text(packages, width=200, stages=stages)
                self.assertNotIn('[--', page)
                self.assertNotIn('[bags...]', page)
                self.assertNotIn('$ ', page)
                lines = page.splitlines()
                for command in packages[0]['commands']:
                    noun = command['name'].rsplit(' ', 1)[0]
                    if command['level'] != 'core' or stages and f' {noun} …' in page:
                        continue                         # with a plan, the rest of a noun's entries are one row
                    row = re.compile(rf'^.*[ ▲] {re.escape(command["name"])}( {{2,}}|$)')
                    hits = [line for line in lines if row.match(line)]
                    self.assertGreaterEqual(len(hits), 1, command['name'])
                    self.assertIn(astro_help.short(command), hits[0])
                    if not stages:
                        self.assertEqual(len(hits), 1, command['name'])

    def test_plan_groups_the_overview_in_order(self):
        commands = self.packages()[0]['commands']
        self.assertEqual(astro_help.plan_words('astro task --task nav (then more)'), ['task'])
        self.assertEqual(astro_help.plan_words('astro rec start field --x 1'), ['rec', 'start', 'field'])
        groups = [(stage['name'], [c['name'] for c in mine])
                  for stage, mine in astro_help.plan_groups(commands, self.STAGES)]
        self.assertEqual(groups, [('bring up', ['up', 'status', 'down']), ('record', ['rec start', 'mark']),
                                  ('wrap up', ['rec stop', 'down'])])    # run/then repeat, an also is named once
        stage = astro_help.plan_stage_of(commands, self.STAGES)
        self.assertEqual((stage['down'], stage['rec stop'], stage.get('help')), ('bring up', 'wrap up', None))
        page = astro_help.text(self.packages(), width=120, stages=self.STAGES)
        self.assertRegex(page, r'Day plan: bring up → record → wrap up')
        self.assertRegex(page, r'\n1 bring up +up +start')
        self.assertIn('\nother · astro\n', page)
        self.assertLess(page.index('1 bring up'), page.index('2 record'))
        self.assertLess(page.index('3 wrap up'), page.index('other · astro'))

    def test_short_falls_back_to_the_summarys_first_clause_never_mid_word(self):
        self.assertEqual(astro_help.short({'short': 'start it', 'summary': 'x'}), 'start it')
        self.assertEqual(astro_help.clause("Start the robot's software (each part on its computer). Run it first."),
                         "start the robot's software")
        self.assertEqual(astro_help.clause('GPS status, e.g. fixed; more'), 'GPS status')
        self.assertEqual(astro_help.clause('[control] Drive it - by hand'), 'drive it - by hand')
        long = astro_help.clause('alpha bravo charlie delta echo foxtrot golf hotel india juliet kilo lima')
        self.assertTrue(long.endswith('…') and len(long) <= astro_help.SHORT + 1, long)
        self.assertTrue('alpha bravo charlie delta echo foxtrot golf hotel india juliet'.startswith(long[:-1]))

    def test_common_and_more_options(self):
        rule = command(name='x', params=[{'name': '--json', 'type': 'bool'}, {'name': '--seed', 'type': 'int'},
                                         {'name': '--source', 'choices': ['a', 'b'], 'default': 'a'},
                                         {'name': '--date', 'required': True},
                                         {'name': '--list', 'type': 'bool', 'more': False},
                                         {'name': '--speed', 'type': 'float', 'more': True}, {'name': 'file'}])
        self.assertEqual([p['name'] for p in rule['params'] if p['more']], ['--json', '--seed', '--speed'])
        package = {'package': 'p', 'summary': '', 'commands': [rule], 'path': ''}
        page = astro_help.text([package], exact=('p', 'x'), width=100)
        self.assertRegex(page, r'\n  --source a\|b +')
        self.assertRegex(page, r'\n  <file> +')
        self.assertNotIn('--json', page)
        self.assertIn('3 more options and how it runs: astro help x --more', page)
        full = astro_help.text([package], exact=('p', 'x'), width=100, more=True)
        for name in ('--json', '--seed', '--speed', '--source', '$ x'):
            self.assertIn(name, full)

    def test_one_safety_line_and_a_family_shares_its_options(self):
        params = [{'name': '--arena', 'type': 'float', 'default': 0.0, 'description': 'How far it may go, e.g. 5.'},
                  {'name': '--json', 'type': 'bool'}]
        quick = command(name='go quick', control=True, stop='Ctrl-C', summary='[control] Go a bit.', params=params,
                        notes='About 1 min.', examples=['go quick'], run='ros2 run p go quick')
        slow = dict(quick, name='go slow', run='ros2 run p go slow', notes='About 2 min.', examples=[])
        still = command(name='look', summary='Look around.')
        package = {'package': 'p', 'summary': '', 'commands': [quick, slow, still], 'path': ''}
        page = astro_help.text([package], 'go', width=100)
        self.assertEqual(page.count('Moves the robot'), 1)
        self.assertIn('▲ Moves the robot. Stop: Ctrl-C.', page)
        self.assertEqual(page.count('--arena N'), 1)
        self.assertIn('Options (the same for each)', page)
        self.assertIn('$ astro go quick', page)                     # an example as a person types it
        self.assertIn('About 2 min.', page)
        self.assertNotIn('CONTROL', '\n'.join(astro_help.details(quick)))
        self.assertIn('Does not move the robot.', astro_help.text([package], 'look'))

    def test_json_keeps_every_field_and_adds_short_stage_and_more(self):
        import json
        with contextlib.redirect_stdout(io.StringIO()) as out, \
                mock.patch.object(astro_help, 'discover', return_value=(self.packages(), [])), \
                mock.patch.object(astro_help, 'plan_stages', return_value=self.STAGES):
            self.assertEqual(astro_help.main(['--json']), 0)
        rows = {r['name']: r for r in json.loads(out.getvalue())}
        for key in ('package', 'run', 'control', 'stop', 'summary', 'short', 'stage', 'level', 'host', 'place',
                    'interactive', 'params'):
            self.assertIn(key, rows['up'])
        self.assertEqual((rows['up']['stage'], rows['help']['stage']), ('bring up', None))
        self.assertTrue(all('more' in p for r in rows.values() for p in r['params']))


if __name__ == '__main__':
    unittest.main()
