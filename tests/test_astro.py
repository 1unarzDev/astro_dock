"""astro's engine: the pure building blocks (fit, response, apply, log, status) and its verb/help coverage."""
import datetime
import math
import os
from pathlib import Path
import re
import sys
import tempfile
import unittest
import unittest.mock

import numpy
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tools'))
os.environ['ASTRO_FIELD'] = 'off'          # never file field issues from tests

from astro import cli  # noqa: E402
from astro.engine import apply, fit, log, results  # noqa: E402

AXES = ['surge', 'sway', 'yaw']
IDENTITY = [1.0, 0, 0, 0, 1.0, 0, 0, 0, 1.0]


class Fit(unittest.TestCase):
    def test_nav2_caps(self):
        rules = {'delay_s': 0.15, 'stop_distance_m': 1.0, 'ramp_lags': 3.0, 'yaw_tolerance': 0.25}
        t95 = {'surge': 1.5, 'sway': 1.8, 'yaw': 0.45}
        out, why = fit.nav2_limits({'surge': 9, 'sway': 0.1, 'yaw': 9}, {'surge': 9, 'sway': 9, 'yaw': 0.05},
                                   t95, rules, AXES, 'yaw')
        self.assertEqual(why['sway']['velocity'], 'measured')
        self.assertIn('stop_distance_m', why['surge']['velocity'])
        lag = 0.5 + 0.15
        self.assertAlmostEqual(out['velocity'][0], round(1.0 / (lag * 2.5), 4))
        self.assertEqual(out['velocity'][1], 0.1)                             # measured is lower
        self.assertAlmostEqual(out['velocity'][2], round(0.25 / (2 * 0.3), 4))
        self.assertAlmostEqual(out['acceleration'][0], round(1.0 / (lag * 2.5) / (3 * lag), 4))
        self.assertEqual(out['acceleration'][2], 0.05)

    def test_nav2_acceleration_is_a_margin_of_what_the_boat_does(self):
        # A boat's measured limits (11-28): the lag rule gave ax 0.068, az 0.05, ~10x under what it does.
        rules = {'delay_s': 0.15, 'stop_distance_m': 1.0, 'ramp_lags': 3.0, 'yaw_tolerance': 0.25,
                 'accel_margin': 0.5}
        velocity = {'surge': 0.8587, 'sway': 0.46, 'yaw': 1.2638}
        acceleration = {'surge': 0.6881, 'sway': 0.6667, 'yaw': 1.6549}
        t95 = {'surge': 3.744, 'sway': 2.07, 'yaw': 2.291}
        steps = {'yaw+': dict(target=0.632, rise_time=0.19), 'yaw-': dict(target=-0.632, rise_time=0.15)}
        slope = min(fit.step_slope(m) for m in steps.values())
        self.assertAlmostEqual(slope, 0.8 * 0.632 / 0.19)
        out, why = fit.nav2_limits(velocity, acceleration, t95, rules, AXES, 'yaw',
                                   slopes={'yaw': (slope, 0.632)})
        self.assertAlmostEqual(out['acceleration'][0], 0.344, places=3)     # no steps: open-loop acceleration
        self.assertAlmostEqual(out['acceleration'][2], 0.8275)     # steps faster: bounded by it
        self.assertIn('accel_margin 0.5 x acceleration', why['yaw']['acceleration'])
        out, why = fit.nav2_limits(velocity, acceleration, t95, rules, AXES, 'yaw', {'surge': 0.3},
                                   {'surge': (0.4, 0.3)})
        self.assertAlmostEqual(out['acceleration'][0], 0.15)                # the deceleration bounds it
        out, why = fit.nav2_limits(velocity, acceleration, t95, rules, AXES, 'yaw', None, {'surge': (0.2, 0.3)})
        self.assertAlmostEqual(out['acceleration'][0], 0.1)                 # a slower step slope rules
        self.assertIn('step slope at 0.3', why['surge']['acceleration'])
        self.assertEqual(out['velocity'], fit.nav2_limits(velocity, acceleration, t95,
                         dict(rules, accel_margin=None), AXES, 'yaw')[0]['velocity'])  # velocity unchanged

    def test_nav2_velocity_is_a_margin_of_the_held_step_within_the_closed_loop_lag(self):
        # The same boat: the yaw-tolerance rule on the open-loop t95 gave wz 0.1368; steps-yaw held 0.632.
        rules = {'delay_s': 0.15, 'stop_distance_m': 1.0, 'ramp_lags': 3.0, 'yaw_tolerance': 0.25,
                 'velocity_margin': 0.5}
        velocity = {'surge': 0.8587, 'sway': 0.46, 'yaw': 1.2638}
        acceleration = {'surge': 0.6881, 'sway': 0.6667, 'yaw': 1.6549}
        t95 = {'surge': 3.744, 'sway': 2.07, 'yaw': 2.291}
        out, why = fit.nav2_limits(velocity, acceleration, t95, rules, AXES, 'yaw', holds={'yaw': (0.632, 0.19)})
        self.assertEqual(out['velocity'][2], 0.316)
        self.assertIn('velocity_margin 0.5 x held 0.632', why['yaw']['velocity'])
        self.assertEqual(out['velocity'][:2], [0.2861, 0.46])               # no steps: the lag caps as before
        out, why = fit.nav2_limits(velocity, acceleration, t95, rules, AXES, 'yaw', holds={'yaw': (0.632, 1.5)})
        lag = 1.5 / math.log(9) + 0.15                                      # a slow loop: yaw tolerance rules
        self.assertAlmostEqual(out['velocity'][2], round(0.25 / (2 * lag), 4))
        self.assertIn('closed-loop lag', why['yaw']['velocity'])


class Apply(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.state = self.dir / 'state.yaml'
        self.state.write_text(yaml.safe_dump({'other': 1}))
        self.defaults = {'decoupling': IDENTITY, 'decoupling_negative': None}
        self.check = f'{sys.executable} -c "import sys,yaml; d=yaml.safe_load(open(sys.argv[1])); ' \
                     f'sys.exit(abs(d[\'decoupling\'][3]) > 1)"'

    def test_a_power_cut_leaves_the_old_state_or_the_new_and_an_empty_one_is_refused(self):
        from unittest import mock
        from astro import durable
        synced, replaced = [], []
        real_fsync, real_replace = os.fsync, os.replace

        def fsync(fd):
            synced.append(os.path.realpath(f'/proc/self/fd/{fd}'))
            real_fsync(fd)
        with mock.patch.object(durable.os, 'fsync', side_effect=fsync), \
                mock.patch.object(durable.os, 'replace', side_effect=lambda a, b: (replaced.append(b), real_replace(a, b))):
            backup, _ = apply.apply(self.state, [dict(key='gain', value=2.0)], self.defaults, test='t')
        state, history = str(self.state.resolve()), str(apply.history_path(self.state).resolve())
        tmp = [p for p in synced if '.state.yaml.' in p]
        self.assertEqual(replaced, [self.state])                  # renamed over, never written in place
        self.assertTrue(tmp and str(backup.resolve()) in synced and history in synced)   # each on disk first
        self.assertIn(str(self.dir.resolve()), synced)            # and the renames and new files too
        self.assertEqual(sorted(p.name for p in self.dir.iterdir() if p.name.startswith('.')), [])
        with mock.patch.object(durable.os, 'replace', side_effect=OSError('power cut')):
            with self.assertRaises(OSError):                      # cut before the rename: the old state stays
                apply.write_state(self.state, {'gain': 3.0})
        self.assertEqual(yaml.safe_load(self.state.read_text())['gain'], 2.0)
        self.assertEqual([p.name for p in self.dir.iterdir() if p.name.endswith('.tmp')], [])
        self.state.write_text('')                                 # what the boat found after the cut
        empty = self.state.with_name(self.state.name + '.bak-20990101-000000-000000')
        empty.write_text('')                                      # the newest backup cut too: skipped
        for read in (lambda: apply.load_state(self.state),
                     lambda: apply.apply(self.state, [dict(key='gain', value=4.0)], self.defaults)):
            with self.assertRaisesRegex(apply.Broken, rf'state.yaml is empty .*not read as an empty state; '
                                                      rf'newest good backup {backup.name}: cp -p {backup} {self.state}'):
                read()
        self.assertEqual(self.state.read_text(), '')              # refused: nothing written over it
        self.state.write_text('gain: [1, 2\n')
        with self.assertRaisesRegex(apply.Broken, 'is unreadable'):
            apply.load_state(self.state)

    def test_column_and_key_write_backup_check_undo(self):
        changes = [dict(key='decoupling', column=0, value=[1.0, 0.04, -0.07]),
                   dict(key='decoupling_negative', column=0, value=[1.0, 0.1, 0.0], fallback='decoupling'),
                   dict(key='characterization.speed_curves.surge+', value={'d1': 0.4, 'd2': 0.2})]
        backup, diffs = apply.apply(self.state, changes, self.defaults, self.check, AXES,
                                    live=[{'node': '/n', 'param': 'decoupling'}])
        self.assertEqual(diffs[0], ('decoupling[:,surge]', [1.0, 0, 0], [1.0, 0.04, -0.07]))
        data = yaml.safe_load(self.state.read_text())
        self.assertEqual(data['decoupling'], [1.0, 0, 0, 0.04, 1.0, 0, -0.07, 0, 1.0])
        self.assertEqual(data['decoupling_negative'][3], 0.1)          # from decoupling, the fallback
        self.assertEqual(data['characterization']['speed_curves']['surge+'], {'d1': 0.4, 'd2': 0.2})
        self.assertEqual(data['other'], 1)
        self.assertTrue(backup.exists())
        now = datetime.datetime(2026, 11, 24, 13, 7, 2)            # two applies in the same instant
        first, _ = apply.apply(self.state, [dict(key='x', value=1)], {}, None, now=now)
        second, _ = apply.apply(self.state, [dict(key='x', value=2)], {}, None, now=now)
        self.assertNotEqual(first, second)
        with self.assertRaisesRegex(apply.Refused, 'check refused'):    # an undo the check refuses rolls back
            apply.revert(self.state, apply.history(self.state)[-1], self.defaults, self.check)
        self.assertEqual(yaml.safe_load(self.state.read_text())['x'], 2)

    def test_unchanged_writes_nothing(self):
        before = self.state.read_text()
        self.assertEqual(apply.apply(self.state, [dict(key='other', value=1)], {}, self.check), (None, []))
        self.assertEqual(self.state.read_text(), before)
        self.assertEqual(apply.backups(self.state), [])

    def test_refused_check_rolls_back(self):
        before = self.state.read_text()
        with self.assertRaisesRegex(apply.Refused, 'check refused'):
            apply.apply(self.state, [dict(key='decoupling', column=0, value=[1.0, 1.5, 0.0])],
                        self.defaults, self.check, AXES)
        self.assertEqual(self.state.read_text(), before)
        self.assertEqual([p for p in self.dir.iterdir() if p.name != 'state.yaml'], [])

    def test_first_apply_without_a_state_file_undoes_to_none(self):
        self.state.unlink()
        apply.apply(self.state, [dict(key='a.b', value=2)], {}, None)
        self.assertEqual(yaml.safe_load(self.state.read_text()), {'a': {'b': 2}})
        apply.revert(self.state, apply.history(self.state)[0])
        self.assertEqual(yaml.safe_load(self.state.read_text()), {})

    def test_apply_records_its_keys_in_the_history(self):
        now = datetime.datetime(2026, 11, 24, 13, 7, 2)
        backup, _ = apply.apply(self.state, [dict(key='decoupling', column=0, value=[1.0, 0.04, -0.07]),
                                             dict(key='other', value=3)], self.defaults, None, AXES,
                                live=[{'node': '/n', 'param': 'decoupling'}], now=now, test='hydroid-standard',
                                result='/r/couple-surge-130700.yaml')
        [entry] = apply.history(self.state)
        self.assertEqual((entry['id'], entry['time'], entry['test']), (backup.name, '2026-11-24 13:07:02', 'hydroid-standard'))
        self.assertEqual(entry['live'], [{'node': '/n', 'param': 'decoupling'}])
        self.assertEqual([(k['label'], k['old'], k['new']) for k in entry['keys']],
                         [('decoupling[:,surge]', [1.0, 0, 0], [1.0, 0.04, -0.07]), ('other', 1, 3)])
        self.assertIsNone(entry['undone'])

    def test_undo_one_apply_leaves_the_others(self):
        apply.apply(self.state, [dict(key='a', value=1), dict(key='b', value=1)], {}, None, test='one')
        apply.apply(self.state, [dict(key='c', value=2)], {}, None, test='two')
        apply.apply(self.state, [dict(key='decoupling', column=1, value=[0.1, 1.0, 0.0])],
                    self.defaults, None, AXES, test='three')
        one = next(e for e in apply.history(self.state) if e['test'] == 'one')
        self.assertTrue(all(now == item['new'] and not later
                            for item, now, later in apply.plan(self.state, one, self.defaults)))
        done = apply.revert(self.state, one, self.defaults)
        self.assertEqual(sorted(d[0] for d in done), ['a', 'b'])
        data = yaml.safe_load(self.state.read_text())
        self.assertEqual({k: data.get(k) for k in ('a', 'b', 'c', 'other')}, {'a': None, 'b': None, 'c': 2, 'other': 1})
        self.assertEqual(data['decoupling'][1], 0.1)
        three = apply.history(self.state)[0]
        self.assertEqual(three['test'], 'three')
        self.assertTrue(apply.history(self.state)[2]['undone'])
        apply.revert(self.state, three, self.defaults)        # back to the defaults: the key goes again
        self.assertEqual(yaml.safe_load(self.state.read_text()), {'other': 1, 'c': 2})

    def test_a_key_changed_since_is_a_conflict_to_restore_or_skip(self):
        apply.apply(self.state, [dict(key='x', value=1), dict(key='y', value=1)], {}, None, test='first')
        apply.apply(self.state, [dict(key='x', value=2)], {}, None, test='second')
        first = apply.history(self.state)[1]
        rows = {item['label']: (now, [o['test'] for o in later]) for item, now, later in apply.plan(self.state, first)}
        self.assertEqual(rows, {'x': (2, ['second']), 'y': (1, [])})
        apply.revert(self.state, first, skip={'x'})              # skip: the later value stays
        data = yaml.safe_load(self.state.read_text())
        self.assertEqual((data.get('x'), data.get('y')), (2, None))
        apply.apply(self.state, [dict(key='x', value=1), dict(key='y', value=1)], {}, None, test='first')
        apply.apply(self.state, [dict(key='x', value=2)], {}, None, test='second')
        apply.revert(self.state, apply.history(self.state)[1])     # restore anyway
        self.assertEqual(yaml.safe_load(self.state.read_text()), {'other': 1, 'x': 2})  # x was 2 before 'first'

    def test_undo_last_and_list_from_the_cli(self):
        import contextlib
        import io
        from types import SimpleNamespace
        apply.apply(self.state, [dict(key='x', value=1)], {}, None, test='first')
        apply.apply(self.state, [dict(key='y', value=5)], {}, None, test='second')
        robot = SimpleNamespace(state=lambda: self.state, astro={})
        session = SimpleNamespace(robot=robot, spec=SimpleNamespace(defaults=lambda: {}), root=self.dir / 'data',
                                  events=None)
        args = SimpleNamespace(last=True, listing=False)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), unittest.mock.patch.object(cli.config, 'have_ros', lambda: False):
            self.assertEqual(cli.cmd_undo(session, args), 0)
        self.assertRegex(out.getvalue(), r'^Undo: second, applied \d\d:\d\d today\n')
        self.assertIn('  y   now 5  \u2192  back to unset', out.getvalue())
        self.assertRegex(out.getvalue(), r'\nundone: second \(applied \d\d:\d\d\), restored in ')
        self.assertEqual(yaml.safe_load(self.state.read_text()), {'other': 1, 'x': 1})
        self.assertRegex((self.dir / 'data').glob('*/log.txt').__next__().read_text(),
                         r'apply +undone: second \(applied \d\d:\d\d:\d\d\): y \u2192 unset')
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cli.cmd_undo(session, SimpleNamespace(last=False, listing=True)), 0)
        lines = out.getvalue().splitlines()
        self.assertTrue(lines[0].lstrip().startswith('second  '))
        self.assertIn('[undone', lines[0])
        self.assertIn('x unset \u2192 1  (1 key)', lines[1])


class Log(unittest.TestCase):
    def test_line_round_trip(self):
        when = datetime.datetime(2026, 11, 24, 13, 7, 2)
        line = log.format_line('apply', 'couple-surge  decoupling[:,surge] [1, 0, 0] -> [1, 0.04, -0.07]', when)
        self.assertTrue(line.startswith('13:07:02  apply   couple-surge'))
        self.assertEqual(log.parse_line(line),
                         ('13:07:02', 'apply', 'couple-surge  decoupling[:,surge] [1, 0, 0] -> [1, 0.04, -0.07]'))
        self.assertEqual(log.parse_line(log.format_line('mark', 'wind', when))[1:], ('mark', 'wind'))
        self.assertIsNone(log.parse_line('not a log line'))
        with tempfile.TemporaryDirectory() as tmp:
            log.write(tmp, 'mark', 'x', topic=None, echo=False)
            self.assertEqual(log.parse_line(log.read(tmp)[0])[1:], ('mark', 'x'))


    def test_epoch_follows_the_log_clock(self):
        with tempfile.TemporaryDirectory() as tmp:
            day = datetime.date(2026, 11, 24)
            log.day_dir(tmp, day).mkdir(parents=True)
            (log.day_dir(tmp, day) / '.tz').write_text('+0000\n')
            utc = datetime.datetime(2026, 11, 24, 17, 12, 0, tzinfo=datetime.timezone.utc).timestamp()
            self.assertEqual(log.epoch(tmp, day, '17:12:00'), utc)
            (log.day_dir(tmp, day) / '.tz').write_text('-0600\n')
            self.assertEqual(log.epoch(tmp, day, '11:12:00'), utc)


class Status(unittest.TestCase):
    def test_classification_and_next(self):
        defaults = {'decoupling': IDENTITY}
        state = {'decoupling': [1.0, 0, 0, 0.04, 1.0, 0, 0, 0, 1.0]}
        with tempfile.TemporaryDirectory() as tmp:
            day = Path(tmp, '2026-11-24')
            def save(test, at, **fields):
                results.save(day, dict(test=test, **fields), datetime.datetime(2026, 11, 24, *at))
            save('hydroid-quick', (13, 0, 0), status='done', summary='')
            save('hydroid-standard', (13, 2, 0), status='done', changes=[{'key': 'decoupling'}], applied='x')
            save('hydroid-optimized', (13, 4, 0), status='done', changes=[{'key': 'decoupling'}])
            save('hydroid-optimized', (13, 5, 0), status='aborted')
            save('steps-surge', (13, 6, 0), status='done', changes=[{'key': 'c'}],
                 upstream={'decoupling': IDENTITY})                    # ran before hydroid-standard's apply
            save('steps-sway', (13, 8, 0), status='done', changes=[{'key': 'c'}],
                 upstream={'decoupling': state['decoupling']})
            order = ['hydroid-quick', 'hydroid-standard', 'hydroid-optimized', 'steps-surge', 'steps-sway', 'nav2']
            rows = results.statuses(order, tmp, state, defaults)
            self.assertEqual([r[1] for r in rows],
                             ['measured', 'applied', 'aborted', 'stale', 'measured', 'pending'])
            self.assertEqual(results.next_step(rows), 'astro test hydroid-optimized')
            self.assertEqual(results.next_step(rows[3:]), 'astro test steps-surge')
            self.assertEqual(results.next_step(rows[4:]), 'astro apply steps-sway')


class FakeRunner:
    """A first-order boat on a fake clock: speed = level (per axis), tau 0.5 s, odometry at 50 Hz."""
    battery = None

    def __init__(self, *args):
        self.t, self.v, self.rows, self.command = 0.0, [0.0, 0.0, 0.0], [], [0.0, 0.0, 0.0]

    def now(self):
        return self.t

    def wait_ready(self):
        return True

    def gate_state(self, gate):
        return True, None

    def hold(self, command, seconds):
        t0 = self.t
        while self.t - t0 < seconds:
            self.t = round(self.t + 0.02, 6)
            self.v = [v + (c - v) * 0.02 / 0.5 for v, c in zip(self.v, command)]
            self.rows.append((self.t, *self.v, 0.0, 0.0, 0.0, 1000 + self.t))
        return t0, self.t

    def window(self, t0, t1):
        return [r for r in self.rows if t0 <= r[0] <= t1]

    def neutral(self):
        pass

    def close(self):
        pass


def steps_spec(tmp, **topics):
    """A tests file with one steps test on surge, its target from motion_limits (written by a characterization)."""
    tests = Path(tmp, 'tests.yaml')
    tests.write_text(yaml.safe_dump(dict({
        'topics': {'velocity': '/v', 'odom': '/o'}, 'axes': AXES, 'spaces': {'large': {'amp': 0.5}},
        'tests': {'steps-surge': {'type': 'steps', 'axis': 'surge', 'fraction': 0.5,
                                  'limits': 'characterization.motion_limits.velocity',
                                  'baseline_s': 1, 'step_s': 3, 'coast_s': 1}}}, **topics)))
    state = Path(tmp, 'state.yaml')
    state.write_text(yaml.safe_dump({'characterization': {'motion_limits': {'velocity': {'surge': 0.8}}}}))
    return tests, state


class Results(unittest.TestCase):
    def test_steps_result_has_software_and_holds(self):
        from astro.engine import procedures
        with tempfile.TemporaryDirectory() as tmp:
            tests, state = steps_spec(tmp)
            ctx = procedures.Context(procedures.Spec(tests), state, tmp, make_runner=FakeRunner, out=lambda *a: None)
            ctx.software = {'repo': 'abc123', 'workspace': 'def456'}
            data = yaml.safe_load(procedures.run(ctx, 'steps-surge').read_text())
        self.assertEqual(data['software'], {'repo': 'abc123', 'workspace': 'def456'})
        self.assertEqual([data[k] is not None for k in ('test', 'date', 'time')], [True] * 3)
        self.assertEqual(list(data)[-1], 'holds')
        self.assertEqual(len(data['holds']), 2)
        hold = data['holds'][0]
        self.assertEqual(hold['command'], {'axis': 'surge', 'sign': 1, 'level': 0.4, 'efforts': [0.4, 0.0, 0.0]})
        self.assertEqual(len({len(v) for v in hold['samples'].values()}), 1)
        # the samples start with the neutral baseline; the fake stamps are 1000 s off the node clock: no t_sensor
        self.assertEqual(set(hold['samples']), {'t', 'vx', 'vy', 'wz', 'yaw'})
        self.assertAlmostEqual(hold['samples']['t'][0], hold['baseline'][0], delta=0.05)
        self.assertAlmostEqual(len(hold['samples']['t']) / (hold['end'] - hold['baseline'][0]), 30, delta=6)
        self.assertEqual(data['measured']['surge+']['verdict'], 'SETTLED')      # tau 0.5 s settles in 3 s

    def test_old_characterization_types_are_refused(self):
        from astro.engine import procedures
        with tempfile.TemporaryDirectory() as tmp:
            tests = Path(tmp, 'tests.yaml')
            tests.write_text(yaml.safe_dump({'axes': AXES, 'tests': {'still': {'type': 'still'}}}))
            with self.assertRaisesRegex(ValueError, 'must be one of steps, nav2'):
                procedures.Spec(tests)

    def test_t_sensor_only_on_the_node_clock(self):
        from astro.engine import procedures
        ctx = type('C', (), {'holds': []})()
        rows = [(t / 30, 0.1, 0.0, 0.0, 0.0, 0.0, 0.0, t / 30 + 0.01) for t in range(30)]
        procedures.record(ctx, None, [0.1, 0, 0], 0.0, 1.0, rows)
        self.assertIn('t_sensor', ctx.holds[0]['samples'])


class Lane(unittest.TestCase):
    def test_a_hold_taken_by_another_input_aborts(self):
        from astro.engine import procedures
        log = [(0.0, 'idle', 'idle'), (1.0, 'auto', ''), (5.0, 'rc', 'switch MANUAL'), (5.3, 'auto', '')]
        off, bad = procedures.off_lane(log, 2.0, 8.0, 'auto')
        self.assertAlmostEqual(off, 0.3)
        off, bad = procedures.off_lane(log[:3], 2.0, 8.0, 'auto')
        self.assertAlmostEqual(off, 3.0)
        self.assertEqual(bad, ('rc', 'switch MANUAL'))

        class Taken(FakeRunner):
            def hold(self, command, seconds):
                out = super().hold(command, seconds)
                if any(command):
                    self.lane_log.append((self.t - seconds, 'rc', 'switch MANUAL'))
                return out


            def watch(self, lane):
                self.lane_log = []
        with tempfile.TemporaryDirectory() as tmp:      # a steps hold the RC took over aborts the test
            tests, state = steps_spec(tmp, lane={'state': '/m', 'want': 'auto', 'fix': 'GUIDED'})
            runner = Taken()
            ctx = procedures.Context(procedures.Spec(tests), state, tmp, make_runner=lambda *a: runner,
                                     out=lambda *a: None)
            with self.assertRaisesRegex(procedures.Abort, 'input is rc .switch MANUAL.*GUIDED'):
                procedures.run(ctx, 'steps-surge')
            aborted = results.latest(tmp, 'steps-surge')
        self.assertEqual((aborted['status'], aborted['at']), ('aborted', 'step 1/2'))


# What a characterization tool writes for `astro apply` (hydroid export astro, an omni boat; its result file's
# changes as hydroid.export.astro.result writes them): nav2 and steps read these keys.
HYDROID_RESULT = dict(test='hydroid-quick', type='hydroid', layer='L3+L4 hydroid characterization', status='done',
                      changes=[dict(key=f'characterization.speed_curves.{a}{s}', value=dict(d1=0.0, d2=1.2))
                               for a in AXES for s in '+-']
                      + [dict(key=f'characterization.{k}.{a}', value=v[a])
                         for a in AXES for k, v in (('motion_limits.velocity', {'surge': 0.9, 'sway': 0.45, 'yaw': 1.2}),
                                                     ('motion_limits.acceleration', {'surge': 0.6, 'sway': 0.5, 'yaw': 0.8}),
                                                     ('t95', {'surge': 2.0, 'sway': 2.2, 'yaw': 1.5}))]
                      + [dict(key='characterization.mechanical_bias', value={'surge': 0.0, 'sway': 0.0, 'yaw': 0.0})])


class Nav2(unittest.TestCase):
    NAV2 = {'type': 'nav2', 'from': {'velocity': 'characterization.motion_limits.velocity',
                                     'acceleration': 'characterization.motion_limits.acceleration',
                                     'deceleration': 'characterization.motion_limits.deceleration',
                                     't95': 'characterization.t95',
                                     'steps': {'surge': 'steps-surge', 'sway': 'steps-sway', 'yaw': 'steps-yaw'}},
            'rules': {'delay_s': 0.15, 'stop_distance_m': 1.0, 'ramp_lags': 3.0, 'yaw_tolerance': 0.25,
                      'accel_margin': 0.5, 'velocity_margin': 0.5},
            'apply': {'key': 'characterization.nav2_limits'}}

    def run_nav2(self, changes):
        from astro.engine import procedures
        with tempfile.TemporaryDirectory() as tmp:
            tests, state = Path(tmp, 'tests.yaml'), Path(tmp, 'state.yaml')
            tests.write_text(yaml.safe_dump({'axes': AXES, 'rotational': 'yaw', 'tests': {'nav2': self.NAV2}}))
            state.write_text(yaml.safe_dump({'other': 1}))
            apply.apply(state, changes, {}, None, AXES, test='hydroid-quick')
            ctx = procedures.Context(procedures.Spec(tests), state, tmp, out=lambda *a: None)
            return yaml.safe_load(procedures.run(ctx, 'nav2').read_text())

    def test_nav2_runs_on_a_hydroid_result(self):
        data = self.run_nav2(HYDROID_RESULT['changes'])
        velocity = {'surge': 0.9, 'sway': 0.45, 'yaw': 1.2}
        acceleration = {'surge': 0.6, 'sway': 0.5, 'yaw': 0.8}
        want, _ = fit.nav2_limits(velocity, acceleration, {'surge': 2.0, 'sway': 2.2, 'yaw': 1.5},
                                  self.NAV2['rules'], AXES, 'yaw')
        self.assertEqual(data['status'], 'done')
        self.assertEqual(data['changes'], [{'key': 'characterization.nav2_limits', 'value': want}])
        self.assertEqual(want['acceleration'], [0.3, 0.25, 0.4])           # accel_margin x the measured

    def test_nav2_without_an_axis_names_the_characterization(self):
        from astro.engine import procedures
        no_sway = [c for c in HYDROID_RESULT['changes'] if not c['key'].endswith('.sway')]   # a diff-thrust boat
        with self.assertRaisesRegex(procedures.Abort, r'motion_limits.velocity.sway .*hydroid export astro'):
            self.run_nav2(no_sway)


class Verbs(unittest.TestCase):
    def test_help_on_a_dispatched_command_never_runs_it(self):
        import contextlib, io
        from unittest import mock
        with mock.patch('subprocess.call') as call, contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.main(['hot', 'REPO', '--help']), 0)
        call.assert_not_called()
        self.assertIn('hw.sh hot', out.getvalue())

    def test_astro_starts_without_numpy(self):
        import subprocess
        code = ("import sys; sys.modules['numpy'] = None; sys.path.insert(0, sys.argv[1]); "
                "from astro import cli; sys.exit(cli.main(['help', '--list']))")
        run = subprocess.run([sys.executable, '-c', code, str(ROOT / 'tools')], capture_output=True, text=True)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn('astro', run.stdout)

    def test_every_verb_has_a_help_entry_and_every_astro_entry_is_a_verb(self):
        packages, errors = cli.help_module().discover([cli.help_module().OWN])
        self.assertEqual(errors, [])
        runs = [c['run'] for c in packages[0]['commands'] if c['run'].startswith('astro ')]
        named = {re.match(r'astro (\S+)', run).group(1) for run in runs}
        self.assertEqual(named, set(cli.VERBS))
        rec = {run.split()[2] for run in runs if run.startswith('astro rec ')}
        self.assertEqual(rec, {'start', 'stop', 'ls', 'fetch'})


class Stacks(unittest.TestCase):
    SECTION = {'stacks': {
        'sensors': {'host': 'computer', 'run': 'ros2 launch p s.launch.py', 'ready': ['/odom']},
        'camera': {'host': 'camera', 'run': 'ros2 launch p c.launch.py', 'ready': ['/points']},
        'drive': {'host': 'computer', 'run': 'ros2 launch p d.launch.py', 'needs': ['sensors'],
                  'with': {'controller': 'controller:=true'}},
        'nav': {'host': 'computer', 'run': None, 'needs': ['drive'], 'default': False}}}

    def test_defaults_in_profile_order_and_names_pull_their_needs_first(self):
        from astro import stacks
        found = stacks.parse(self.SECTION)
        self.assertEqual([s.name for s in stacks.select(found)], ['sensors', 'camera', 'drive'])
        self.assertEqual([s.name for s in stacks.select(found, ['nav'])], ['sensors', 'drive', 'nav'])
        self.assertEqual(found['nav'].run, '')                         # run: null = started elsewhere
        self.assertEqual(stacks.command(found['drive'], ['controller']), 'ros2 launch p d.launch.py controller:=true')
        with self.assertRaisesRegex(Exception, "no stack 'navv'"):
            stacks.select(found, ['navv'])

    def test_a_commands_needs_start_needs_first_and_conflicts_stop(self):
        from astro import stacks
        found = stacks.parse(self.SECTION)
        down = {}
        stop, start, restart, options = stacks.plan(found, ['drive+controller', 'nope'],
                                                    [{'camera': 'it holds the pins'}, 'sensors'], down)
        self.assertEqual((stop, start, restart, options), ([], ['sensors', 'drive'], [], ['controller']))
        up = {'sensors': (True, {}), 'camera': (True, {}), 'drive': (True, {})}
        stop, start, restart, _ = stacks.plan(found, ['drive+controller'], [{'camera': 'it holds the pins'}], up)
        self.assertEqual((stop, start, restart), ([('camera', 'it holds the pins')], [], ['drive']))
        up['drive'] = (True, {'controller': True})
        self.assertEqual(stacks.plan(found, ['drive+controller', 'nav'], ['camera'], up),
                         ([('camera', '')], [], [], ['controller']))     # nav: run null, up only waits
        self.assertEqual(stacks.split_need('drive+controller'), ('drive', ['controller']))

    def test_ensure_says_why_then_stops_and_starts(self):
        import contextlib
        import io
        from unittest import mock
        from astro import stacks
        robot = mock.Mock(astro=self.SECTION)
        states = {'sensors': (False, {}), 'camera': (True, {}), 'drive': (False, {})}
        out = io.StringIO()
        with mock.patch.object(stacks, 'states_of', return_value=states), \
                mock.patch.object(stacks, 'outside', return_value=('down', {}, [])), \
                mock.patch.object(stacks, 'down') as down, mock.patch.object(stacks, 'up', return_value=0) as up, \
                contextlib.redirect_stdout(out):
            self.assertEqual(stacks.ensure(robot, '/d', 'trial', ['drive+controller'], [{'camera': 'it holds X'}]), 0)
        self.assertEqual(out.getvalue().splitlines(), ['stopping camera (it holds X)',
                                                       'starting sensors (needed by trial)',
                                                       'starting drive (needed by trial)'])
        down.assert_called_once_with(robot, '/d', ['camera'])
        up.assert_called_once_with(robot, '/d', ['sensors', 'drive'], ['controller'], force=True)

    def test_inside_a_container_on_the_stacks_host_it_runs_here_and_unreached_hosts_are_skipped(self):
        import contextlib
        import io
        import subprocess as sp
        from unittest import mock
        from astro import config, remote, stacks
        robot = mock.Mock(astro=self.SECTION)
        robot.env.return_value = {}
        specs = {'computer': ('boat', {'ssh': True, 'container': ''}), 'camera': ('cam', {'ssh': True, 'container': ''})}
        calls = []

        def run(argv, **kw):
            calls.append(argv)
            if argv[0] == 'bash':
                return sp.CompletedProcess(argv, 0, 'astro-ps sensors down\nastro-ps drive up\n', '')
            raise FileNotFoundError('docker')
        out = io.StringIO()
        with mock.patch.object(remote, 'in_container', return_value=True), \
                mock.patch.object(config, 'this_host', return_value='boat'), \
                mock.patch.object(remote, 'place', side_effect=lambda v, h: specs[h]), \
                mock.patch.object(remote, 'words', return_value=(['ssh', 'cam', 'docker', 'exec'], None)), \
                mock.patch.object(stacks.subprocess, 'run', side_effect=run), contextlib.redirect_stdout(out):
            found = stacks.parse(self.SECTION)
            states = stacks.states_of(robot, [found['sensors'], found['camera'], found['drive']], [])
        self.assertEqual(calls[0][:2], ['bash', '-c'])                  # this host: no docker exec
        self.assertEqual(states, {'sensors': (False, {}), 'drive': (True, {}), 'camera': None})
        self.assertEqual(out.getvalue(), 'cam not reached: skipping camera\n')
        self.assertEqual(stacks.plan(found, ['camera', 'drive'], ['camera'], states)[:2], ([], ['sensors']))

    def test_a_stack_whose_ready_topics_publish_without_its_process_is_used_not_started_twice(self):
        import contextlib
        import io
        from unittest import mock
        from astro import stacks
        hand = {'/odom': ['/ekf_local']}
        self.assertEqual(stacks.classify(False, hand), 'external')
        self.assertEqual(stacks.classify(False, {'/odom': []}), 'down')
        self.assertEqual(stacks.classify(True, hand), 'up')
        self.assertEqual(stacks.duplicates(hand), [])
        self.assertEqual(stacks.duplicates({'/odom': ['/ekf_local', '/ekf_local'], '/x': ['/a', '/b']}),
                         ['DUPLICATE: /odom has 2 publishers (ekf_local x2)', 'DUPLICATE: /x has 2 publishers (a, b)'])
        robot = mock.Mock(astro=self.SECTION)
        states = {'sensors': (False, {}), 'camera': (False, {}), 'drive': (False, {})}
        where = {'sensors': ('external', hand, []), 'drive': ('down', {}, [])}
        out = io.StringIO()
        with mock.patch.object(stacks, 'states_of', return_value=states), \
                mock.patch.object(stacks, 'outside', side_effect=lambda v, s: where[s.name]), \
                mock.patch.object(stacks, 'up', return_value=0) as up, contextlib.redirect_stdout(out):
            self.assertEqual(stacks.ensure(robot, '/d', 'trial', ['drive']), 0)
        self.assertEqual(out.getvalue().splitlines(), ['sensors already running (started outside astro); using it',
                                                       'starting drive (needed by trial)'])
        up.assert_called_once_with(robot, '/d', ['drive'], [], force=True)
        out = io.StringIO()                                 # astro up refuses it unless --force
        with mock.patch.object(stacks, 'outside', return_value=('external', hand, [])), \
                mock.patch.object(stacks, 'run_on') as run_on, mock.patch.object(stacks, 'host_of', return_value='h'), \
                mock.patch.object(stacks.clock, 'guard', return_value=True), \
                mock.patch.object(stacks.log, 'write'), contextlib.redirect_stdout(out):
            self.assertEqual(stacks.up(robot, '/d', ['sensors'], []), 0)
        self.assertEqual(out.getvalue(), 'sensors already running (started outside astro); using it\n')
        run_on.assert_not_called()
        section = {'stacks': dict(self.SECTION['stacks'], drive=dict(self.SECTION['stacks']['drive'],
                                                                     stop='pkill -f {name}@{host}'))}
        robot, out = mock.Mock(astro=section), io.StringIO()   # --with restarts it when it has a stop: line
        drive = iter([('external', hand, [])] * 2 + [('down', {}, [])])
        with mock.patch.object(stacks, 'outside', side_effect=lambda v, s: next(drive) if s.name == 'drive'
                               else ('external', hand, [])), \
                mock.patch.object(stacks, 'run_on', return_value=(0, ['astro-stack started'])) as run_on, \
                mock.patch.object(stacks, 'host_of', return_value='h'), mock.patch.object(stacks, 'clean_shm'), \
                mock.patch.object(stacks, 'probe', return_value={'/odom': 9.0}), \
                mock.patch.object(stacks.time, 'sleep'), \
                mock.patch.object(stacks.clock, 'guard', return_value=True), \
                mock.patch.object(stacks.log, 'write'), contextlib.redirect_stdout(out):
            self.assertEqual(stacks.up(robot, '/d', ['drive'], ['controller']), 0)
        self.assertEqual(out.getvalue().splitlines()[:2],
                         ['sensors already running (started outside astro); using it',
                          'drive runs outside astro: restarting it with controller'])
        self.assertEqual(run_on.call_args_list[0].args[2], 'pkill -f drive@computer')
        self.assertIn('controller:=true', run_on.call_args_list[1].args[2])
        robot, out = mock.Mock(astro=self.SECTION), io.StringIO()   # astro's own copy without it: the same
        with mock.patch.object(stacks, 'outside', side_effect=lambda v, s: ('up', hand, []) if s.name == 'drive'
                               else ('external', hand, [])), \
                mock.patch.object(stacks, 'states_of', return_value={'drive': (True, {})}), \
                mock.patch.object(stacks, 'run_on', return_value=(0, ['astro-stack started'])) as run_on, \
                mock.patch.object(stacks, 'host_of', return_value='h'), mock.patch.object(stacks, 'clean_shm'), \
                mock.patch.object(stacks, 'probe', return_value={'/odom': 9.0}), \
                mock.patch.object(stacks.clock, 'guard', return_value=True), \
                mock.patch.object(stacks.log, 'write'), contextlib.redirect_stdout(out):
            self.assertEqual(stacks.up(robot, '/d', ['drive'], ['controller']), 0)
        self.assertIn('drive runs without controller: restarting it with controller', out.getvalue().splitlines())
        self.assertIn('kill -INT', run_on.call_args_list[0].args[2])
        self.assertIn('controller:=true', run_on.call_args_list[1].args[2])

    def test_status_asks_each_host_once_all_hosts_at_once(self):
        import threading
        import time
        from unittest import mock
        from astro import stacks
        section = {'stacks': dict(self.SECTION['stacks'], loc={'host': 'computer', 'run': None, 'ready': ['/odom']},
                                  lidar={'host': 'lidar', 'run': 'x', 'ready': ['/scan']})}
        robot = mock.Mock(astro=section)
        answers = {   # per host: what its one survey call prints
            'computer': 'astro-reached\nastro-ps sensors down - - -\nastro-ps drive up 41 1000 /d/drive.log\n'
                        'astro-rates {"/odom": 211.0, "_dead": false, "_pubs": {"/odom": ["/ekf_local", "/ekf_local"]}}',
            'camera': 'astro-reached\nastro-ps camera down - - /d/camera.log\n'
                      'astro-rates {"/points": 0.0, "_dead": false, "_pubs": {"/points": []}}',
            'lidar': ''}                                               # not reached
        calls, inside = [], []

        def run_on(v, stack, script, stdin=None, **kw):
            calls.append(stack.host)
            inside.append(threading.active_count())
            time.sleep(0.2)                                            # each host's call waits on the network
            return 0, answers[stack.host].splitlines()
        with mock.patch.object(stacks, 'host_of', side_effect=lambda v, st: st.host), \
                mock.patch.object(stacks, 'run_on', side_effect=run_on), \
                mock.patch.object(stacks.time, 'time', return_value=1000 + 3725):
            begin = time.monotonic()
            found = {r[0]: r for r in stacks.rows(robot)}
            took = time.monotonic() - begin
            script = stacks.survey_script(stacks.by_host(robot, stacks.parse(section).values())['computer'], 'D', 3, 2)
        self.assertEqual(sorted(calls), ['camera', 'computer', 'lidar'])  # one call per host, not per stack
        self.assertLess(took, 0.5)                                     # together, not one after the other
        self.assertEqual({n: r[1] for n, r in found.items()},
                         {'sensors': 'up (external)', 'camera': 'down', 'drive': 'up', 'nav': 'up*', 'loc': 'up*',
                          'lidar': 'unreachable'})
        self.assertEqual(found['drive'][3], '1:02:05')
        self.assertEqual(found['camera'][4:6], ('', '/d/camera.log'))  # down: no rates, its last log
        lines = stacks.table(list(found.values()))
        self.assertIn('/odom 211Hz (2 pubs)', lines[0])
        self.assertIn('DUPLICATE: /odom has 2 publishers (ekf_local x2)', lines)
        self.assertEqual(script.count('python3 - '), 1)               # one probe for all the host's topics
        self.assertIn('python3 - 3 2 0 5 /odom ||', script)

    def test_a_probe_returns_once_every_topics_answer_is_known(self):
        import time
        import types
        from unittest import mock
        from astro import probe
        published = {'/fast': ['/a'], '/quiet': ['/b']}               # /gone: nobody publishes it
        subs = {}

        class Node:
            def get_topic_names_and_types(self):
                return [(t, ['std_msgs/msg/String']) for t in published]

            def get_publishers_info_by_topic(self, topic):
                return [mock.Mock(node_namespace='/', node_name=n[1:]) for n in published.get(topic, [])]

            def create_subscription(self, kind, topic, callback, qos):
                subs[topic] = callback

            def destroy_node(self):
                pass

        def spin_once(node, timeout_sec):
            time.sleep(0.01)
            if '/fast' in subs:
                subs['/fast'](None)                                   # about 100 Hz; /quiet never sends
        rclpy = types.SimpleNamespace(init=lambda **kw: None, create_node=lambda name: Node(), spin_once=spin_once,
                                      try_shutdown=lambda: None)
        fakes = {'rclpy': rclpy, 'rclpy.qos': mock.MagicMock(), 'rclpy.signals': mock.MagicMock(),
                 'rosidl_runtime_py': mock.MagicMock(), 'rosidl_runtime_py.utilities': mock.MagicMock()}
        with mock.patch.dict(sys.modules, fakes):
            begin = time.monotonic()
            out = probe.rates(['/fast', '/gone'], timeout=0.2, window=0.3, absent=0.4)
            fast = time.monotonic() - begin
            subs.clear()
            begin = time.monotonic()
            silent = probe.rates(['/quiet'], timeout=0.5, window=5, absent=3)
            idle = time.monotonic() - begin
        self.assertTrue(0.4 <= fast < 1.0)             # /gone, no publisher: discovery's 0.4 s, not the timeout's
        self.assertGreater(out['/fast'], 20)
        self.assertEqual((out['/gone'], out['_pubs']['/gone']), (0.0, []))
        self.assertLess(idle, 1.0)                     # a silent publisher: the timeout, and no window
        self.assertEqual((silent['/quiet'], silent['_pubs']['/quiet']), (0.0, ['/b']))

    def test_up_starts_stacks_whose_needs_are_up_together_and_a_failed_need_stops_the_rest(self):
        import contextlib
        import io
        import threading
        import time
        from unittest import mock
        from astro import stacks
        robot = mock.Mock(astro=self.SECTION)
        began, lock = {}, threading.Lock()

        def start(v, stack, script, *a, **kw):
            with lock:
                began[stack.name] = time.monotonic()
            time.sleep(0.2)
            return 0, ['astro-stack exited - - l' if 'sensors' in script and fail else 'astro-stack started 1 2 l']
        for fail in (False, True):
            began.clear()
            out = io.StringIO()
            with mock.patch.object(stacks, 'outside', return_value=('down', {}, [])), \
                    mock.patch.object(stacks, 'run_on', side_effect=start), \
                    mock.patch.object(stacks, 'probe', side_effect=lambda v, st, t: {r: 30.0 for r in st.ready}), \
                    mock.patch.object(stacks, 'host_of', side_effect=lambda v, st: st.host), \
                    mock.patch.object(stacks.log, 'write'), mock.patch.object(stacks.fieldlog, 'auto'), \
                    mock.patch.object(stacks.clock, 'guard', return_value=True), contextlib.redirect_stdout(out):
                code = stacks.up(robot, '/d', [], [])
            lines = out.getvalue().splitlines()
            if not fail:
                self.assertEqual(code, 0)
                self.assertLess(abs(began['camera'] - began['sensors']), 0.1)     # no needs between them
                self.assertGreaterEqual(began['drive'] - began['sensors'], 0.2)   # drive needs sensors up
                self.assertEqual(sorted(l.split()[0] for l in lines), ['camera', 'drive', 'sensors'])
            else:
                self.assertEqual(code, 1)
                self.assertNotIn('drive', began)
                self.assertIn('stopping here: drive need sensors (astro logs sensors)', lines)
                self.assertIn('camera   up      camera  /points 30Hz', lines)    # the other host's stack still came up

    def test_up_refuses_hosts_whose_clock_is_off_from_the_home_host(self):
        import contextlib
        import io
        from unittest import mock
        from astro import clock, stacks
        hosts = {h: {'ssh': True, 'address': f'10.0.0.{i}', 'roles': [r], 'user': '', 'via': '', 'container': ''}
                 for i, (h, r) in enumerate((('main', 'computer'), ('cam', 'camera')))}
        robot = mock.Mock(astro=dict(self.SECTION, home='computer'))
        robot.hosts.return_value = hosts
        synced = ['astro-chrony', 'astro-src ^,*,10.0.0.1,2,6,377']

        def answer(at, sources=synced, sudo=True):
            return clock.parse([f'astro-clock {1000 + at}'] + sources + (['astro-sudo'] if sudo else []),
                               {0: 1000})
        cases = {   # name: (the hosts' answers, up's exit code, lines)
            'in range': ({'main': answer(0.3), 'cam': answer(0.9), '': answer(0)}, 0, []),
            'too far': ({'main': answer(0), 'cam': answer(-29967723, sudo=False), '': answer(0)}, 1,
                        ['clock: cam is -346 d 20 h from main (more than 1 s); fix: on cam (no passwordless sudo), '
                         'as its owner: sudo chronyc makestep, or setup.linux.sh --components clock',
                         'not starting: stacks on hosts whose clocks differ stamp their data wrongly (astro clock shows all)']),
            'home off from here': ({'main': answer(-29967723), 'cam': answer(-29967723), '': answer(0)}, 1,
                                   ['clock: main is -346 d 20 h from this machine (more than 1 s); fix: astro clock --fix',
                                    'not starting: stacks on hosts whose clocks differ stamp their data wrongly (astro clock shows all)']),
            'no source': ({'main': answer(0, ['astro-chrony', 'astro-src ^,?,10.0.0.9,0,6,0']),
                           'cam': answer(0, ['astro-timesyncd unsynced']), '': answer(0, [])}, 0,
                          ['clock warning: main follows no time source (NOT synced: 10.0.0.9 unreachable)',
                           'clock warning: cam follows no time source (timesyncd NOT synced)']),
            'unreachable': ({'main': answer(0), 'cam': clock.parse([], {}), '': answer(0)}, 0,
                            ['clock check: cam not reached']),
        }
        for name, (found, code, lines) in cases.items():
            out = io.StringIO()
            with mock.patch.object(clock, 'ask', side_effect=AssertionError('no ssh in tests')), \
                    contextlib.redirect_stdout(out):
                ok = clock.guard(robot, ['main', 'cam'], measure_one=lambda h: found[h])
            self.assertEqual((ok, out.getvalue().splitlines()), (code == 0, lines), name)
        with mock.patch.object(clock, 'guard', return_value=False), mock.patch.object(stacks, 'run_on') as run_on, \
                mock.patch.object(stacks, 'host_of', side_effect=lambda v, st: st.host):
            self.assertEqual(stacks.up(robot, '/d', [], []), 1)         # refused: nothing started
        run_on.assert_not_called()
        self.assertTrue(clock.guard(mock.Mock(astro={'clock': {'max_offset': 0}}), ['x']))   # 0: no check

    def test_a_tests_recorder_starts_while_its_node_comes_up(self):
        import contextlib
        import io
        import time
        from unittest import mock
        from astro import config, rec
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = Path(tmp, 'bin')
            bin_dir.mkdir()
            ros2 = bin_dir / 'ros2'              # bag record runs until stopped (or exits: FAKE_DIE); topic pub
            ros2.write_text('#!/bin/sh\ncase "$1 $2" in "bag record") [ -n "$FAKE_DIE" ] && exit 1; exec sleep 30;; '
                            '*) sleep 0.5;; esac\n')      # waits for the recorder to subscribe
            ros2.chmod(0o755)
            Path(tmp, 'bags.yaml').write_text('lean: [/odom]\n')
            robot = mock.Mock(astro={'events': '/events'})
            robot.data_root.return_value = Path(tmp, 'data')
            robot.path.return_value = Path(tmp, 'bags.yaml')
            for die in ('1', ''):          # a recorder that exits, then one that runs
                env = {'PATH': f'{bin_dir}:{os.environ["PATH"]}', 'FAKE_DIE': die}
                with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(io.StringIO()) as out:
                    begin = time.monotonic()
                    ready = rec.start(robot, ['lean', 'hydroid-quick'], wait=False)
                    returned = time.monotonic() - begin
                    if die:
                        with self.assertRaisesRegex(config.Error, 'ros2 bag record exited'):
                            ready()
                        self.assertIsNone(rec.running(robot.data_root()))
                        continue
                    self.assertEqual(out.getvalue(), '')     # the start line once it is in the bag
                    ready()
                    waited = time.monotonic() - begin
                    self.assertIn('rec     start', out.getvalue())
                    pid, _ = rec.running(robot.data_root())
                    os.killpg(pid, 15)
                self.assertLess(returned, 0.3)               # no fixed second: the node comes up meanwhile
                self.assertGreaterEqual(waited, 0.5)         # the test waits for the recorder's subscription

    def test_a_latched_gate_is_read_even_when_its_publisher_is_found_late(self):
        import json
        import time
        import types
        from unittest import mock
        from astro.engine import runner as runner_module
        estop = {'state': '/pwm/status', 'held': 'estop.latched', 'cause': 'estop.cause'}
        mux = {'state': '/mux/state', 'held': 'hold'}
        found_at = {'/pwm/status': 0.4, '/mux/state': 0.0}     # discovery: the e-stop node after the timeout
        latched = {'/pwm/status': {'estop': {'latched': True, 'cause': 'button'}}, '/mux/state': {'hold': None}}
        subs, qos_seen = {}, []

        class Node:
            def create_subscription(self, kind, topic, callback, qos):
                qos_seen.append(qos)
                subs[topic] = callback
                return topic

            def destroy_subscription(self, sub):
                pass

            def get_publishers_info_by_topic(self, topic):
                return ['pub'] if topic in found_at and time.monotonic() - begin >= found_at[topic] else []

        delivered = set()

        def spin_once(node, timeout_sec):
            time.sleep(0.01)
            for topic, callback in subs.items():     # a latched state arrives once its publisher is matched
                if topic not in delivered and node.get_publishers_info_by_topic(topic):
                    delivered.add(topic)
                    callback(types.SimpleNamespace(data=json.dumps(latched[topic])))
        qos = mock.MagicMock()
        fakes = {'rclpy.qos': qos, 'std_msgs': mock.MagicMock(), 'std_msgs.msg': mock.MagicMock()}
        with mock.patch.dict(sys.modules, fakes), mock.patch.object(runner_module, 'DISCOVER_S', 0.8):
            for gone in (False, True):
                if gone:
                    found_at.pop('/pwm/status')                     # its node is not running at all
                run = runner_module.Runner.__new__(runner_module.Runner)
                run.node, run.rclpy = Node(), types.SimpleNamespace(spin_once=spin_once)
                subs.clear()
                delivered.clear()
                begin = run.began = time.monotonic()
                states = run.gate_states([estop, mux], timeout=0.2)
                took = time.monotonic() - begin
                if not gone:
                    self.assertEqual(states, [(True, 'button'), (True, None)])   # the latch holds the test
                    self.assertLess(took, 0.7)                     # as soon as it came, not discovery's limit
                else:
                    self.assertEqual(states, [(False, None), (True, None)])
                    self.assertTrue(0.8 <= took < 1.2)             # waited for discovery, then gave up
        qos.QoSProfile.assert_called_with(depth=1, reliability=qos.ReliabilityPolicy.RELIABLE,
                                          durability=qos.DurabilityPolicy.TRANSIENT_LOCAL)   # matches a latch

    def test_stale_fast_dds_files_go_and_held_ones_stay(self):
        import subprocess
        import time
        from astro import stacks
        script = stacks.SHM_SCRIPT.replace('/dev/shm/', '{d}/')      # the same script on a scratch directory
        with tempfile.TemporaryDirectory() as tmp:
            for name in ('fastrtps_dead', 'sem.fastrtps_dead', 'fastrtps_held', 'other'):
                Path(tmp, name).write_text('x')
                os.utime(Path(tmp, name), (time.time() - 60,) * 2)
            with open(Path(tmp, 'fastrtps_held')):
                out = subprocess.run(['bash', '-c', script.replace('{d}', tmp)], capture_output=True, text=True).stdout
            self.assertEqual(out.split()[-1], '2')
            self.assertEqual(sorted(os.listdir(tmp)), ['fastrtps_held', 'other'])

    def test_a_stacks_file_gives_the_stacks_and_the_profile_changes_them(self):
        from astro import stacks
        team = {'run': 'bring {name} on {host}', 'stacks': {
            'sensors': {'host': ['computer', 'camera'], 'launch': 'theirs',
                        'ready': {'computer': ['/fcu'], 'camera': ['/points']}},
            'loc': {'host': 'computer', 'needs': ['sensors'], 'ready': ['/odom']},
            'percept': {'host': 'camera', 'needs': ['sensors', 'loc'], 'run': 'ros2 run p percept'},
            'nav': {'host': 'computer', 'needs': ['loc', 'percept'], 'default': False}}}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, 'layers.yaml')
            path.write_text(yaml.safe_dump(team, sort_keys=False))
            section = {'stacks_file': str(path), 'stacks': {'loc': {'run': None}, 'mission': {'host': 'computer'}}}
            found = stacks.parse(section)
        self.assertEqual(list(found), ['sensors@computer', 'sensors@camera', 'loc', 'percept', 'nav', 'mission'])
        self.assertEqual((found['sensors@camera'].run, found['sensors@camera'].ready), ('bring sensors on camera', ['/points']))
        self.assertEqual((found['loc'].run, found['loc'].ready), ('', ['/odom']))     # the profile's run: null wins
        self.assertEqual(found['percept'].run, 'ros2 run p percept')
        # a need of a stack on several hosts is its share on the same host
        self.assertEqual(found['loc'].needs, ['sensors@computer'])
        self.assertEqual(found['percept'].needs, ['sensors@camera', 'loc'])
        self.assertEqual([s.name for s in stacks.select(found, ['sensors'])], ['sensors@computer', 'sensors@camera'])
        self.assertEqual([s.name for s in stacks.select(found, ['nav'])],
                         ['sensors@computer', 'loc', 'sensors@camera', 'percept', 'nav'])
        up = {'sensors@camera': (True, {}), 'sensors@computer': (False, {})}
        self.assertEqual(stacks.plan(found, ['percept'], ['sensors'], up)[:2],
                         ([('sensors@camera', '')], ['sensors@computer', 'percept']))

    def test_profile_errors_name_the_stack(self):
        from astro import config, stacks
        for bad, word in (({'a': {'run': 'x'}}, 'needs host'), ({'a': {'host': 'h', 'needs': ['b']}}, "needs 'b'"),
                          ({'a': {'host': 'h', 'rn': 'x'}}, 'unknown rn'),
                          ({'a': {'host': 'h', 'needs': ['b']}, 'b': {'host': 'h', 'needs': ['a']}}, 'needs itself')):
            with self.assertRaisesRegex(config.Error, word):
                stacks.select(stacks.parse({'stacks': bad}))

    def test_a_stack_starts_detached_in_its_hosts_container_over_ssh(self):
        import shlex
        from astro import remote, stacks
        robot = type('V', (), {'name': 'boat', 'hosts_kind': {'container': {'name': 'dev'}},
                                'hosts': lambda self: HOSTS})()
        HOSTS = {'boat-computer': {'user': 'u', 'address': '10.0.0.5', 'ssh': True, 'container': '', 'via': '',
                                   'workspace': '', 'roles': ['computer']}}
        host, spec = remote.place(robot, 'computer')                   # by role
        script = stacks.start_script('drive', 'ros2 launch p d.launch.py', stacks.data_expr({}))
        with tempfile.TemporaryDirectory() as run, unittest.mock.patch.dict(os.environ, {'XDG_RUNTIME_DIR': run}):
            argv, env = remote.words(robot, host, spec, script)
            self.assertEqual(oct(os.stat(Path(run, 'astro-ssh')).st_mode & 0o777), '0o700')
            with unittest.mock.patch.dict(os.environ, {'ASTRO_SSH_MUX': '0'}):
                self.assertEqual(remote.mux_options(), [])
        self.assertEqual((host, env, argv[:3], argv[-2]), ('boat-computer', None, ['ssh', '-o', 'ConnectTimeout=8'],
                                                           'u@10.0.0.5'))
        self.assertIn('ControlMaster=auto', argv)              # one shared connection per host, reused
        self.assertIn(f'ControlPath={run}/astro-ssh/%C', argv)
        inner = shlex.split(argv[-1].split('docker exec -i ', 1)[1])
        self.assertEqual(inner[-4:-1], ['${c:-dev}', 'bash', '-c'])            # the whole script is one bash -c word
        self.assertIn('tmux -L astro new-session -d -s "$n"', inner[-1])  # never the default tmux server
        self.assertIn('setsid -f bash', inner[-1])
        self.assertIn('${ASTRO_DATA:-', inner[-1])
        self.assertNotIn('BASH_ENV', argv[-1])                  # a stack's start gets the container's ROS setup
        light, _ = remote.words(robot, host, spec, stacks.ps_script(['drive'], 'D'), light=True)
        self.assertIn('docker exec -i -e TZ="$(tail -n1 /etc/localtime 2>/dev/null)" -e BASH_ENV= ', light[-1])
        self.assertEqual(stacks.data_expr({'data': 'bags/sim'}), '"${ROS_WS:-$PWD}"/bags/sim')

    def test_start_ps_stop_round_trip_in_a_shell(self):
        import shutil, subprocess
        from astro import stacks
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = Path(tmp, 'bin')                     # the tools the scripts use, but no tmux: setsid
            bin_dir.mkdir()
            for tool in ('bash', 'mkdir', 'date', 'cat', 'ps', 'tr', 'setsid', 'sleep', 'tail', 'sed', 'rm', 'tee'):
                (bin_dir / tool).symlink_to(shutil.which(tool))
            data, env = repr(tmp), {'PATH': str(bin_dir), 'HOME': tmp}
            def sh(script):
                return subprocess.run(['bash', '-c', script], env=env, capture_output=True, text=True, timeout=30).stdout
            self.assertIn('astro-stack started', sh(stacks.start_script('s', 'echo hi; sleep 30', data)))
            self.assertIn('astro-stack running', sh(stacks.start_script('s', 'echo hi; sleep 30', data)))
            self.assertIn('astro-ps s up', sh(stacks.ps_script(['s'], data)))
            self.assertIn('astro-stack stopped', sh(stacks.stop_script('s', data)))  # SIGINT reaches it
            self.assertIn('astro-ps s down', sh(stacks.ps_script(['s'], data)))
            out = sh(stacks.start_script('bad', 'echo boom; exit 3', data))
            self.assertIn('astro-stack exited', out)
            self.assertIn('astro-log boom', out)


if __name__ == '__main__':
    unittest.main()
