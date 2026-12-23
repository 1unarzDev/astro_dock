"""astro's engine: the pure building blocks (fit, response, apply, log, status) and its verb/help coverage."""
import datetime
import math
import os
from pathlib import Path
import re
import sys
import tempfile
import time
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
    def test_speed_curve_recovers_d1_d2(self):
        d1, d2 = 0.4, 0.25
        points = [(v, math.sqrt(d1 * v + d2 * v * v)) for v in (0.3, 0.7, 1.1)]
        curve = fit.speed_curve(points)
        self.assertAlmostEqual(curve['d1'], d1, places=6)
        self.assertAlmostEqual(curve['d2'], d2, places=6)
        self.assertAlmostEqual(fit.speed_at(curve['d1'], curve['d2'], points[1][1]), 0.7, places=6)

    def test_negative_term_is_dropped_and_the_other_refit(self):
        # Pure quadratic drag plus a concave bend: lstsq gives d1 < 0, so d1 drops and d2 alone is refit.
        points = [(v, math.sqrt(0.5 * v * v - 0.05 * v)) for v in (0.5, 1.0, 1.5)]
        curve = fit.speed_curve(points)
        self.assertEqual(curve['d1'], 0.0)
        self.assertGreater(curve['d2'], 0.0)
        single = fit.speed_curve([(0.8, 0.6)])            # one level: linear only
        self.assertEqual(single['d2'], 0.0)
        self.assertAlmostEqual(single['d1'], 0.36 / 0.8)

    def test_search_converges_when_cross_velocity_goes_as_sqrt_force(self):
        # quadratic drag: the cross velocity is sgn(F) sqrt|F| of a force linear in the column (sim couple-surge)
        f0, jac = numpy.array([0.0035, -0.0074]), numpy.array([[0.96, -0.70], [-0.25, 1.09]])
        measure = lambda c: tuple(math.copysign(math.sqrt(abs(f)), f) for f in f0 + jac @ numpy.array(c))  # noqa
        search = fit.Search((0.05, 0.05), max_holds=4, square=True)
        while not search.done:
            search.add(measure(search.column))
        self.assertTrue(search.result()['converged'])
        self.assertLessEqual(search.result()['holds'], 4)

    def test_refine_converges_on_linear_coupling(self):
        y0, jac = numpy.array([0.12, -0.08]), numpy.array([[0.9, 0.2], [-0.1, 1.1]])
        measure = lambda c: tuple(y0 + jac @ numpy.array(c))       # noqa: E731
        out = fit.refine(measure, (0.0, 0.0), (0.01, 0.01), max_holds=5)
        self.assertTrue(out['converged'])
        numpy.testing.assert_allclose(out['column'], -numpy.linalg.solve(jac, y0), atol=1e-6)
        search = fit.Search((0.01, 0.01), max_holds=5)              # the stepwise form agrees
        while not search.done:
            search.add(measure(search.column))
        numpy.testing.assert_allclose(search.result()['column'], out['column'], atol=1e-9)

    def test_t95_of_a_first_order_rise(self):
        tau, t_on = 0.6, 2.0
        t = numpy.arange(0, 12, 0.01)
        y = numpy.where(t < t_on, 0.0, 1.3 * (1 - numpy.exp(-(t - t_on) / tau)))
        self.assertAlmostEqual(fit.t95(t, y, t_on, 12.0), 3 * tau, delta=0.02)
        y[(t > 2.3) & (t < 2.32)] = 1.3                       # one noisy sample over the line early on
        self.assertAlmostEqual(fit.t95(t, y, t_on, 12.0), 3 * tau, delta=0.02)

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


class Response(unittest.TestCase):
    def test_drift_removed_at_each_heading(self):
        current = (0.2, -0.1)                       # world-frame drift
        def rows(body, yaw, t0):
            c, s = math.cos(yaw), math.sin(yaw)
            # body velocity seen = boat's own + the current rotated into the body
            vx = body[0] + c * current[0] + s * current[1]
            vy = body[1] - s * current[0] + c * current[1]
            return [(t0 + i * 0.1, vx, vy, 0.0, yaw) for i in range(20)]
        baseline = rows((0.0, 0.0), 0.3, 0)
        hold = rows((0.5, 0.02), 1.4, 5)            # the boat turned between baseline and hold
        out = fit.response(baseline, hold)
        numpy.testing.assert_allclose(out, [0.5, 0.02, 0.0], atol=1e-9)
        main, cross = fit.cross_response(out, 0, 1)
        self.assertAlmostEqual(cross[0], 0.04)

    def test_coasted_allows_a_steady_current(self):
        from astro.engine.procedures import coasted
        steady = [(i * 0.1, 0.2, -0.1, 0.0, 0.0) for i in range(20)]               # drifting, not coasting
        slowing = [(i * 0.1, 1.0 - 0.05 * i, 0.0, 0.0, 0.0) for i in range(20)]
        self.assertTrue(coasted(steady))
        self.assertFalse(coasted(slowing))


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
                                live=[{'node': '/n', 'param': 'decoupling'}], now=now, test='couple-surge',
                                result='/r/couple-surge-130700.yaml')
        [entry] = apply.history(self.state)
        self.assertEqual((entry['id'], entry['time'], entry['test']), (backup.name, '2026-11-24 13:07:02', 'couple-surge'))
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
            save('still', (13, 0, 0), status='done', summary='')
            save('couple-surge', (13, 2, 0), status='done', changes=[{'key': 'decoupling'}], applied='x')
            save('couple-sway', (13, 4, 0), status='done', changes=[{'key': 'decoupling'}])
            save('couple-sway', (13, 5, 0), status='aborted')
            save('speed-surge', (13, 6, 0), status='done', changes=[{'key': 'c'}],
                 upstream={'decoupling': IDENTITY})                    # ran before couple-surge's apply
            save('speed-sway', (13, 8, 0), status='done', changes=[{'key': 'c'}],
                 upstream={'decoupling': state['decoupling']})
            order = ['still', 'couple-surge', 'couple-sway', 'speed-surge', 'speed-sway', 'nav2']
            rows = results.statuses(order, tmp, state, defaults)
            self.assertEqual([r[1] for r in rows],
                             ['measured', 'applied', 'aborted', 'stale', 'measured', 'pending'])
            self.assertEqual(results.next_step(rows), 'astro test couple-sway')
            self.assertEqual(results.next_step(rows[3:]), 'astro test speed-surge')
            self.assertEqual(results.next_step(rows[4:]), 'astro apply speed-sway')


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


class Results(unittest.TestCase):
    def test_speed_result_has_software_and_holds(self):
        from astro.engine import procedures
        with tempfile.TemporaryDirectory() as tmp:
            tests = Path(tmp, 'tests.yaml')
            tests.write_text(yaml.safe_dump({
                'topics': {'effort': '/e', 'odom': '/o'}, 'axes': AXES,
                'spaces': {'large': {'amp': 0.5, 'levels': [0.3, 0.6]}},
                'tests': {'speed-surge': {'type': 'speed', 'axis': 'surge', 'baseline_s': 1, 'settle_s': 2,
                                          'measure_s': 1, 'coast_s': 1, 'apply': {'key': 'c'}}}}))
            ctx = procedures.Context(procedures.Spec(tests), Path(tmp, 'state.yaml'), tmp, make_runner=FakeRunner,
                                     out=lambda *a: None)
            ctx.software = {'repo': 'abc123', 'workspace': 'def456'}
            data = yaml.safe_load(procedures.run(ctx, 'speed-surge').read_text())
        self.assertEqual(data['software'], {'repo': 'abc123', 'workspace': 'def456'})
        self.assertEqual([data[k] is not None for k in ('test', 'date', 'time')], [True] * 3)
        self.assertEqual(list(data)[-1], 'holds')
        self.assertEqual(len(data['holds']), 4)
        hold = data['holds'][0]
        self.assertEqual(hold['command'], {'axis': 'surge', 'sign': 1, 'level': 0.3, 'efforts': [0.3, 0.0, 0.0]})
        lengths = {len(v) for v in hold['samples'].values()}
        self.assertEqual(len(lengths), 1)
        self.assertNotIn('settle', hold)
        # the samples start with the neutral baseline; the fake stamps are 1000 s off the node clock: no t_sensor
        self.assertEqual(set(hold['samples']), {'t', 'vx', 'vy', 'wz', 'yaw'})
        self.assertAlmostEqual(hold['samples']['t'][0], hold['baseline'][0], delta=0.05)
        self.assertEqual((hold['baseline'][1] <= hold['start'] <= hold['measure'][0], hold['measure'][1]),
                         (True, hold['end']))
        self.assertAlmostEqual(len(hold['samples']['t']) / (hold['end'] - hold['baseline'][0]), 30, delta=6)

    def test_t_sensor_only_on_the_node_clock(self):
        from astro.engine import procedures
        ctx = type('C', (), {'holds': []})()
        rows = [(t / 30, 0.1, 0.0, 0.0, 0.0, 0.0, 0.0, t / 30 + 0.01) for t in range(30)]
        procedures.record(ctx, None, [0.1, 0, 0], 0.0, 1.0, rows)
        self.assertIn('t_sensor', ctx.holds[0]['samples'])

    def test_still_conditions(self):
        from astro.engine import procedures
        calm = [(t * 0.05, 0.1, 0.0, 0.001 * (-1) ** t, 0.0) for t in range(400)]   # a steady 0.1 m/s current
        found = procedures.conditions(calm, [0.004, 0.003, 0.001], fit.drift(calm), {}, 'abc123')
        self.assertEqual(found, {'verdict': 'ok', 'ceiling': 'L7', 'drift_trust': True, 'state': 'abc123'})
        gusty = [(t * 0.05, 0.05 if t < 200 else 0.25, 0.0, 0.0, 0.0) for t in range(400)]   # current picks up
        found = procedures.conditions(gusty, [0.1, 0.01, 0.01], fit.drift(gusty), {}, 'abc123')
        self.assertEqual((found['verdict'], found['ceiling'], found['drift_trust']), ('rough', 'L4', False))


class DriverRunner(FakeRunner):
    """FakeRunner a person drives: the script's (efforts, seconds) are what the mux applies, at 25 Hz."""
    SCRIPT = [([0, 0, 0], 12)] + [step for j in (0, 1, 2) for sign in (1, -1) for level in (0.2, 0.35, 0.5)
                                  for step in (([sign * level if k == j else 0 for k in range(3)], 4.5),
                                               ([0, 0, 0], 3))]

    def __init__(self, *args):
        super().__init__(*args)
        self.efforts, self.script = [], list(self.SCRIPT)

    def listen(self, topic):
        pass

    def hold(self, command, seconds):
        t0 = self.t
        while self.t - t0 < seconds:
            effort, left = self.script[0] if self.script else ([0, 0, 0], 1)
            self.efforts.append((self.t, *effort))     # the mux applies it, then the boat responds
            super().hold(effort, 0.04)
            if self.script:
                self.script[0] = (effort, left - 0.04)
                if self.script[0][1] <= 1e-9:
                    self.script.pop(0)
        return t0, self.t


class Watch(unittest.TestCase):
    def spec(self, tmp, axes):
        tests = Path(tmp, 'tests.yaml')
        tests.write_text(yaml.safe_dump({
            'topics': {'applied': '/a', 'odom': '/o'}, 'axes': axes,
            'tests': {'watch': {'type': 'watch', 'max_s': 300, 'apply': {'key': 'c', 'version': 1}}}}))
        return procedures_module().Spec(tests)

    def test_driving_covers_and_fits_the_speed_curves(self):
        procedures = procedures_module()
        with tempfile.TemporaryDirectory() as tmp:
            spec = self.spec(tmp, AXES)
            seen = []
            ctx = procedures.Context(spec, Path(tmp, 'state.yaml'), tmp, make_runner=DriverRunner, out=seen.append)
            data = yaml.safe_load(procedures.run(ctx, 'watch').read_text())
        self.assertEqual(data['measured']['coverage'], 1.0, seen)
        self.assertEqual(data['measured']['ended'], 'complete')
        changes = {c['key']: c['value'] for c in data['changes']}
        # the fake boat's steady speed equals its effort: e^2 = v^2, so d1 ~ 0 and d2 ~ 1
        self.assertAlmostEqual(changes['c.speed_curves.surge+']['d2'], 1.0, delta=0.05)
        self.assertLess(changes['c.speed_curves.surge+']['d1'], 0.05)
        self.assertAlmostEqual(changes['c.t95.surge'], 1.5, delta=0.15)     # the fake's tau 0.5 s: t95 = 3 tau
        self.assertEqual(len(data['holds']), 18)

    def test_cross_term_probes_against_a_turn_then_takes_the_secant(self):
        procedures = procedures_module()

        class Turning(DriverRunner):
            """Surging turns the boat: yaw rate -0.2 per unit surge effort, less 50 per unit of the decoupling's
            yaw-from-surge entry (what that entry does through the mixer), so the entry that zeroes it is 0.004."""
            entry = 0.0

            def hold(self, command, seconds):
                t0 = self.t
                while self.t - t0 < seconds:
                    effort, left = self.script[0] if self.script else ([0, 0, 0], 1)
                    self.efforts.append((self.t, *effort))
                    plant = list(effort)
                    plant[2] += effort[0] * (-0.2 + 50 * self.entry)
                    FakeRunner.hold(self, plant, 0.04)
                    if self.script:
                        self.script[0] = (effort, left - 0.04)
                        if self.script[0][1] <= 1e-9:
                            self.script.pop(0)
                return t0, self.t
        with tempfile.TemporaryDirectory() as tmp:
            tests = Path(tmp, 'tests.yaml')
            tests.write_text(yaml.safe_dump({
                'topics': {'applied': '/a', 'odom': '/o'}, 'axes': AXES, 'rotational': 'yaw',
                'tests': {'watch': {'type': 'watch', 'max_s': 300, 'max_turn': 1.0, 'upstream': ['decoupling'],
                                    'cross': {'key': 'decoupling', 'rows': ['yaw'], 'probe': 0.004, 'min_quality': 0},
                                    'apply': {'key': 'c'}}}}))
            state = Path(tmp, 'state.yaml')
            state.write_text(yaml.safe_dump({'decoupling': [1.0, 0, 0, 0, 1.0, 0, 0, 0, 1.0]}))
            ctx = procedures.Context(procedures.Spec(tests), state, tmp, make_runner=Turning, out=lambda *a: None)
            first = yaml.safe_load(procedures.run(ctx, 'watch').read_text())
            self.assertEqual(first['measured']['cross_terms']['yaw<-surge']['how'], 'probe')
            self.assertEqual([c['value'] for c in first['changes'] if c['key'] == 'decoupling'], [[1.0, 0.0, 0.004]])
            self.assertIn('score', first['quality'])
            state.write_text(yaml.safe_dump({'decoupling': [1.0, 0, 0, 0, 1.0, 0, 0.002, 0, 1.0]}))
            Turning.entry = 0.002                # a different entry in force: two points, so a secant
            second = yaml.safe_load(procedures.run(ctx, 'watch').read_text())
        term = second['measured']['cross_terms']['yaw<-surge']
        self.assertTrue(term['how'].startswith('secant'), term)
        self.assertAlmostEqual(term['next'], 0.004, delta=0.0005)

    def test_cross_term_builds_on_each_signs_column_in_force(self):
        procedures = procedures_module()
        with tempfile.TemporaryDirectory() as tmp:
            tests = Path(tmp, 'tests.yaml')
            tests.write_text(yaml.safe_dump({
                'topics': {'applied': '/a', 'odom': '/o'}, 'axes': AXES, 'rotational': 'yaw',
                'tests': {'watch': {'type': 'watch', 'max_s': 300, 'max_turn': 1.0,
                                    'cross': {'key': 'decoupling', 'signed': 'decoupling_negative', 'rows': ['yaw'],
                                              'probe': 0.004, 'tolerance': 0.0, 'min_pushes': 2},
                                    'apply': {'key': 'c'}}}}))
            state = Path(tmp, 'state.yaml')       # reverse has its own surge column (entry 0.01) and sway entry
            state.write_text(yaml.safe_dump({'decoupling': [1.0, 0, 0, 0.02, 1.0, 0, 0, 0, 1.0],
                                             'decoupling_negative': [1.0, 0, 0, 0.02, 1.0, 0, 0.01, 0, 1.0]}))
            ctx = procedures.Context(procedures.Spec(tests), state, tmp, make_runner=DriverRunner, out=lambda *a: None)
            data = yaml.safe_load(procedures.run(ctx, 'watch').read_text())
        terms = data['measured']['cross_terms']
        self.assertEqual(terms['yaw<-surge+']['entry'], 0.0)
        self.assertEqual(terms['yaw<-surge-']['entry'], 0.01)
        for change in data['changes']:      # the other entries of each column stay as they were in force
            if change['key'] == 'decoupling_negative':
                self.assertEqual((change['column'], change['value'][:2], change['fallback']), (0, [1.0, 0.02], 'decoupling'))

    def test_coast_fit_recovers_drag_over_mass(self):
        a, b, v, t, rows = 0.4, 1.2, 0.8, 0.0, []
        while t < 5:                              # v' = -a v - b v^2, integrated finely
            rows.append((t, v))
            for _ in range(10):
                v += (-a * v - b * v * v) * 0.002
            t += 0.02
        found = fit.coast([r[0] for r in rows], [r[1] for r in rows])
        self.assertAlmostEqual(found[0], a, delta=0.05)
        self.assertAlmostEqual(found[1], b, delta=0.15)

    def test_one_thruster_pushes_and_the_weak_late_one(self):
        procedures = procedures_module()
        o = procedures.watch_options({})
        singles = [(t * 0.04, 1, 0.3) for t in range(60)] + [(2.6 + t * 0.04, 1, 0.0) for t in range(10)]
        self.assertEqual(procedures.single_runs(singles + [(9.0, 2, 0.3)], o), [(1, 1, 0.3, 0.0, 2.36)])
        def push(i, yaw, speed, delay):
            return dict(thruster=i, sign=1, level=0.3, yaw_own=yaw, speed=speed, delay=delay)
        names = ['FL', 'FR', 'RR', 'RL']
        weak = [push(0, 0.40, 0.20, 0.20), push(1, 0.25, 0.13, 0.45), push(2, 0.41, 0.21, 0.2), push(3, 0.40, 0.20, 0.2)]
        text = ' '.join(procedures.thruster_report(weak, names)['verdicts'])
        self.assertIn('FR fwd 0.3: weak', text)
        self.assertIn('FR fwd 0.3: starts late', text)
        self.assertNotIn('FL', text)
        mounted = [push(0, 0.40, 0.20, 0.2), push(1, 0.40, 0.20, 0.2), push(2, 0.41, 0.20, 0.2), push(3, 0.30, 0.20, 0.2)]
        text = ' '.join(procedures.thruster_report(mounted, names)['verdicts'])
        self.assertIn('RL fwd 0.3: same push, different turn', text)      # speed matches, yaw off: mounting

    def test_mixed_commands_are_not_holds(self):
        procedures = procedures_module()
        o = procedures.watch_options({})
        steady = [(t * 0.04, 0.3, 0.0, 0.0) for t in range(120)]
        mixed = [(t * 0.04, 0.3, 0.2, 0.0) for t in range(120)]
        self.assertEqual([r[0] for r in procedures.runs(steady, o)[0]], [])     # still running: not closed
        self.assertEqual(procedures.runs(steady + [(4.9, 0, 0, 0)], o)[0][0][:4], ('hold', 0, 1, 0.3))
        self.assertEqual(procedures.runs(mixed + [(4.9, 0, 0, 0)], o)[0], [])


def procedures_module():
    from astro.engine import procedures
    return procedures


def mixed_wrench(command, plus, minus):
    """The body wrench a command makes through a thruster stack's law: each axis decoupled alone through its
    signed column, mixed per thruster, thrust e|e| summed per thruster, desaturated; wrench = M^T T / 4."""
    mixer = ((-1.0, 1.0, 1.0), (-1.0, -1.0, -1.0), (1.0, -1.0, 1.0), (1.0, 1.0, -1.0))
    thrust = [0.0] * 4
    for k, value in enumerate(command):
        matrix = plus if value >= 0 else minus
        part = [matrix[3 * row + k] * value for row in range(3)]
        for i, row in enumerate(mixer):
            e = sum(g * p for g, p in zip(row, part))
            thrust[i] += e * abs(e)
    peak = max(1.0, *(math.sqrt(abs(f)) for f in thrust))      # uniform desaturation of the efforts
    efforts = [math.copysign(math.sqrt(abs(f)), f) / peak for f in thrust]
    thrust = [e * abs(e) for e in efforts]
    return [sum(mixer[i][k] * thrust[i] for i in range(4)) / 4 for k in range(3)]


class PlantRunner(FakeRunner):
    """FakeRunner whose steady velocity is a hull's response to the mixed wrench of the live matrices."""
    HULL = numpy.array([[1.0, 0.0, 0.0], [0.15, 1.0, 0.0], [-0.12, 0.0, 1.0]])   # cross coupling to fix

    def __init__(self, *args):
        super().__init__()
        self.live, self.calls = {'decoupling': list(IDENTITY), 'decoupling_negative': list(IDENTITY)}, []

    def set_params(self, node, values):
        self.calls.append(dict(values))
        self.live.update({k: list(v) for k, v in values.items()})

    def hold(self, command, seconds):
        wrench = mixed_wrench(command, self.live['decoupling'], self.live['decoupling_negative'])
        return super().hold(list(self.HULL @ numpy.array(wrench)), seconds)


class Couple(unittest.TestCase):
    def test_the_measured_column_applied_zeroes_the_cross_response(self):
        from astro.engine import procedures
        live = [{'node': '/driver', 'param': 'decoupling', 'key': 'decoupling'},
                {'node': '/driver', 'param': 'decoupling_negative', 'key': 'decoupling_negative'}]
        with tempfile.TemporaryDirectory() as tmp:
            tests = Path(tmp, 'tests.yaml')
            tests.write_text(yaml.safe_dump({
                'topics': {'effort': '/e', 'odom': '/o'}, 'axes': AXES, 'spaces': {'large': {'amp': 0.5}},
                'tests': {'couple-surge': {'type': 'couple', 'axis': 'surge', 'holds': 8, 'tolerance': [0.01, 0.01],
                                           'baseline_s': 1, 'settle_s': 4, 'measure_s': 2, 'min_response': 0.01, 'drag': 'linear',
                                           'apply': {'key': 'decoupling', 'signed': 'decoupling_negative',
                                                     'live': live}}}}))
            state = Path(tmp, 'state.yaml')
            state.write_text(yaml.safe_dump({'decoupling': IDENTITY, 'decoupling_negative': IDENTITY}))
            runner = PlantRunner()
            ctx = procedures.Context(procedures.Spec(tests), state, tmp, make_runner=lambda *a: runner,
                                     out=lambda *a: None)
            data = yaml.safe_load(procedures.run(ctx, 'couple-surge').read_text())
        self.assertEqual(runner.live, {'decoupling': IDENTITY, 'decoupling_negative': IDENTITY})   # restored
        self.assertEqual(set(runner.calls[0]), {'decoupling', 'decoupling_negative'})               # one request
        plus, minus = list(IDENTITY), list(IDENTITY)
        for change in data['changes']:
            matrix = plus if change['key'] == 'decoupling' else minus
            for row, value in enumerate(change['value']):
                matrix[3 * row] = value
        for sign in (1, -1):
            v = PlantRunner.HULL @ numpy.array(mixed_wrench([0.5 * sign, 0, 0], plus, minus))
            self.assertLess(abs(v[1] / v[0]), 0.012)
            self.assertLess(abs(v[2] / v[0]), 0.012)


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
        runner = Taken()
        runner.lane_log = []
        ctx = type('C', (), {'spec': type('S', (), {'lane': {'state': '/m', 'want': 'auto', 'fix': 'GUIDED'}})()})()
        runner.hold([0.3, 0, 0], 2)
        with self.assertRaisesRegex(procedures.Abort, 'input is rc .switch MANUAL.*GUIDED'):
            procedures.check_lane(ctx, runner, 0.0, 2.0)


class Verbs(unittest.TestCase):
    def test_help_on_a_dispatched_command_never_runs_it(self):
        import contextlib, io
        from unittest import mock
        with mock.patch('subprocess.call') as call, contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.main(['hot', 'REPO', '--help']), 0)
            self.assertEqual(cli.main(['hot', 'REPO', '--help', '--more']), 0)
        call.assert_not_called()
        short, full = out.getvalue().split('hot — ', 2)[1:]
        self.assertIn('astro help hot --more', short)
        self.assertIn('hw.sh hot', full)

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
        self.assertEqual(rec, {'start', 'stop', 'ls', 'fetch', 'sync'})


class Stacks(unittest.TestCase):
    SECTION = {'stacks': {
        'sensors': {'host': 'computer', 'run': 'ros2 launch p s.launch.py', 'ready': ['/odom']},
        'camera': {'host': 'camera', 'run': 'ros2 launch p c.launch.py', 'ready': ['/points']},
        'drive': {'host': 'computer', 'run': 'ros2 launch p d.launch.py', 'needs': ['sensors'],
                  'with': {'controller': 'controller:=true'}},
        'nav': {'host': 'computer', 'run': None, 'needs': ['drive'], 'default': False}}}

    @staticmethod
    def by_outside(robot, found, *args):
        """outside_all from a test's stubbed outside: one stack at a time."""
        from astro import stacks
        return {s.name: stacks.outside(robot, s)[0] for s in found}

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
        with mock.patch.object(stacks, 'states_and_hand', return_value=(states, {})), \
                mock.patch.object(stacks, 'outside_all', side_effect=self.by_outside), \
                mock.patch.object(stacks, 'outside', return_value=('down', {}, [])), \
                mock.patch.object(stacks, 'stop_stacks', return_value=[]) as down, mock.patch.object(stacks, 'up', return_value=0) as up, \
                contextlib.redirect_stdout(out):
            self.assertEqual(stacks.ensure(robot, '/d', 'trial', ['drive+controller'], [{'camera': 'it holds X'}]), 0)
        self.assertEqual(out.getvalue().splitlines(), ['stopping camera (it holds X)',
                                                       'starting sensors (needed by trial)',
                                                       'starting drive (needed by trial)'])
        down.assert_called_once_with(robot, '/d', ['camera'])
        up.assert_called_once_with(robot, '/d', ['sensors', 'drive'], {'drive': ['controller']}, by='trial',
                                   seen={'sensors': 'down', 'drive': 'down'})

    # a team's layers as a boat ran them on 2026-12-20: sensors on two hosts, perception on the camera's
    BOAT = {'stacks': {
        'sensors': {'host': ['boat', 'cam'], 'run': 'L sensors', 'ready': {'boat': ['/rc'], 'cam': ['/points']}},
        'localization': {'host': 'boat', 'run': 'L loc', 'needs': ['sensors'], 'ready': ['/odom/local']},
        'perception': {'host': 'cam', 'run': 'L perception', 'needs': ['sensors', 'localization'],
                       'ready': ['/perception/fp']},
        'drive': {'host': 'boat', 'run': 'L drive', 'needs': ['localization'], 'ready': ['/pwm'],
                  'with': {'controller': 'controller:=true', 'log': 'log:=true'}},
        'navigation': {'host': 'boat', 'run': 'L nav', 'needs': ['localization', 'perception', 'drive'],
                       'ready': ['/local/fp'], 'default': False,
                       'with': {'pool': 'preset:=pool', 'ladder_04': 'preset:=ladder_04',
                                'ladder_06': 'preset:=ladder_06'}}}}

    def boat(self, world, outside=None, start_fails=(), delay=0.0, hand=None):
        """Patches that run up/down/ensure against WORLD ({stack: its run line} of astro's running copies, changed
        by starts and stops): states from it, start and stop scripts acting on it, probes answering at once.
        OUTSIDE: {stack: classify} of copies started elsewhere (their publishers); HAND: {stack: left_over's rows} of
        those the process check finds. Returns (patches, calls [(verb, stack, line)])."""
        import contextlib
        import threading
        import time as clock_time
        from unittest import mock
        from astro import stacks
        calls, lock = [], threading.Lock()
        outside = outside or {}

        def states_of(robot, found, options, say=True):
            return {s.name: (s.name in world, {o: s.options[o] in world.get(s.name, '').split()
                                               for o in options if o in s.options}) for s in found if s.run}

        def run_on(robot, stack, script, *a, **kw):
            verb, name, line = script.split(' ', 2) if script.startswith(('START ', 'STOP ')) else ('other', '', '')
            clock_time.sleep(delay)
            with lock:
                calls.append((verb, name, line))
                if verb == 'STOP':
                    world.pop(name, None)
                    return 0, ['astro-stack stopped 1 2 l', 'astro-looked']
                if verb == 'START':
                    if name in start_fails:
                        return 1, ['astro-stack exited - - l']
                    world[name] = line
                    return 0, ['astro-stack started 1 2 l']
            return 0, []

        def probe(robot, stack, timeout, window=None):
            clock_time.sleep(delay)
            return {t: 10.0 for t in stack.ready} if stack.name in world else {}
        stack = contextlib.ExitStack()
        for name, value in (('states_and_hand', lambda *a, **kw: (states_of(*a, **kw), dict(hand or {}))), ('run_on', run_on), ('probe', probe),
                            ('start_script', lambda name, line, data, env=None: f'START {name} {line}'),
                            ('stop_script', lambda name, data, left='': f'STOP {name} -'),
                            ('host_of', lambda robot, st: st.host), ('clean_shm', lambda *a: None),
                            ('outside_all', lambda robot, found, *a: {s.name: outside.get(s.name, 'down') for s in found}),
                            ('outside', lambda robot, st, *a: (outside.get(st.name, 'up' if st.name in world else 'down'),
                                                               {}, []))):
            stack.enter_context(mock.patch.object(stacks, name, side_effect=value))
        stack.enter_context(mock.patch.object(stacks.clock, 'guard', return_value=True))
        stack.enter_context(mock.patch.object(stacks.log, 'write'))
        stack.enter_context(mock.patch.object(stacks.fieldlog, 'auto'))
        return stack, calls

    def all_up(self):
        return {'sensors@boat': 'L sensors', 'sensors@cam': 'L sensors', 'localization': 'L loc',
                'perception': 'L perception', 'drive': 'L drive log:=true', 'navigation': 'L nav preset:=ladder_04'}

    def test_down_stops_what_needs_a_stack_never_its_needs(self):
        import contextlib
        import io
        from unittest import mock
        from astro import stacks
        found = stacks.parse(self.BOAT)
        self.assertEqual([s.name for s in stacks.dependents(found, ['drive'])], ['drive', 'navigation'])
        self.assertEqual([s.name for s in stacks.dependents(found, ['sensors'])],
                         ['sensors@boat', 'sensors@cam', 'localization', 'perception', 'drive', 'navigation'])
        self.assertEqual([s.name for s in stacks.dependents(found, ['localization'])],
                         ['localization', 'perception', 'drive', 'navigation'])
        world = self.all_up()
        patches, calls = self.boat(world)
        with patches, contextlib.redirect_stdout(io.StringIO()):
            stacks.down(mock.Mock(astro=self.BOAT), '/d', ['drive'])
        self.assertEqual([(v, n) for v, n, _ in calls], [('STOP', 'navigation'), ('STOP', 'drive')])
        self.assertEqual(sorted(world), ['localization', 'perception', 'sensors@boat', 'sensors@cam'])

    def test_down_fails_when_a_stack_still_runs_or_its_computer_is_out_of_reach(self):
        import contextlib
        import io
        from unittest import mock
        from astro import stacks
        ran, other = 'astro-proc 12 L nav', 'astro-proc 34 L nav x'
        lost, drives, nobodys = (f'astro-prog {pid} {launch} {whose} /ws/lib/p/{name} --ros-args' for pid, launch, whose, name in (
            (56, 'lost', 'navigation', 'planner'), (78, 'lost', 'drive', 'thruster'), (90, 'lost', '-', 'odd')))
        for sim, lines, code, words in ((False, ['astro-stack down', 'astro-looked'], 0, '  down  '),
                                        (False, ['astro-stack stopped 1 2 l', 'astro-looked'], 0, '  stopped  '),
                                        (False, ['astro-stack down', ran, other, 'astro-looked'], 1,
                                         'astro on boat kill -INT 12 34'),
                                        (False, ['astro-stack stopped 1 2 l', ran, 'astro-looked'], 1, 'STILL RUNNING'),
                                        (False, ['astro-stack down', lost, 'astro-looked'], 1,        # its launch was killed
                                         'astro on boat kill -TERM 56'),
                                        (False, ['astro-stack stopped 1 2 l', lost, 'astro-looked'], 1, 'STILL RUNNING'),
                                        (False, ['astro-stack down', drives, 'astro-looked'], 0, '  down  '),
                                        (False, ['astro-stack down', nobodys, 'astro-looked'], 1, 'NOT CHECKED'),
                                        (False, ['astro-stack down'], 1, 'NOT CHECKED'),       # no python, or cut off
                                        (False, [], 1, '  unreachable  '),
                                        (True, ['astro-stack down'], 0, '  down  ')):
            asked, out = [], io.StringIO()
            with mock.patch.object(stacks, 'run_on', side_effect=lambda r, s, script, **kw: (0, asked.append(script) or lines)), \
                    mock.patch.object(stacks, 'host_of', return_value='boat'), mock.patch.object(stacks.log, 'write'), \
                    contextlib.redirect_stdout(out):
                got = stacks.down(mock.Mock(astro=self.BOAT, is_sim=sim, instance=0), '/d', ['navigation'])
            self.assertEqual(got, code, lines)
            self.assertIn(words, out.getvalue())
            self.assertEqual('astro-looked' in asked[0], not sim)      # a simulator's containers see each other
            if code:
                self.assertNotIn('  down  ', out.getvalue())

    LAYERS = {'stacks': {n: {'host': h, 'run': f'ros2 launch nav bringup.launch.py layers:={n} role:={{host}} deps:=false',
                             'needs': needs, 'default': default, 'launch': launch}
                         for n, h, needs, default, launch in (
                             ('sensors', ['boat', 'cam'], [], True, 'nav/sensors.launch.py'),
                             ('drive', 'boat', ['sensors'], True, 'hardware/drive.launch.py'),
                             ('perception', 'cam', ['sensors'], True, 'nav/perception.launch.py'),
                             ('navigation', 'boat', ['perception', 'drive'], False, 'nav/navigation.launch.py'),
                             ('mapping', 'boat', ['sensors'], False, 'nav/mapping.launch.py'))}}

    def test_a_stack_started_by_hand_is_recognised_however_its_launch_was_written(self):
        from unittest import mock
        from astro import config, stacks
        with mock.patch.object(config, 'find'), mock.patch.object(config, 'load_yaml', return_value=self.LAYERS):
            found = stacks.parse({'stacks_file': 'nav/layers.yaml'})
        ros2, bring = '/usr/bin/python3 /opt/ros/jazzy/bin/ros2 launch ', 'nav bringup.launch.py'
        for args, names in (
                (f'{bring} layers:=drive role:=boat deps:=false', 'drive'),        # astro's own line
                (f'{bring} layers:=drive', 'sensors@boat sensors@cam drive'),      # the README's: with its needs
                (f'{bring} deps:=false layers:=mapping,drive controller:=true', 'drive mapping'),
                (f'{bring} layers:=mapping, drive deps:=0', 'drive mapping'),      # was quoted
                (f'{bring} layers:=navigation role:=boat', 'sensors@boat drive navigation'),
                (bring, 'sensors@boat sensors@cam drive perception'),              # this computer's defaults
                (f'{bring} role:=boat', 'sensors@boat drive'),
                ('-d /ws/src/nav/launch/bringup.launch.py layers:=drive deps:=false', 'drive'),
                ('hardware drive.launch.py', 'drive'),
                (f'{bring} layers:=sensors', 'sensors@boat sensors@cam'),
                (f'{bring} layers:=mapping deps:=false', 'mapping'),
                (f'{bring} layers:=nothing_of_ours', ''),
                ('other bringup.launch.py layers:=drive', ''), ('other drive.launch.py', '')):
            got = [n for n, s in found.items() if stacks.runs(s, found, ros2 + args)]
            want = names.split()
            if 'role:=' not in args:
                got, want = sorted(got), sorted(want + (['perception'] if 'navigation' in args else []))
            elif 'navigation' in args:
                got = [n for n in got if n != 'perception']          # the camera computer's: it isn't asked there
            self.assertEqual(got, want, args)
        for args in ('ssh boat ros2 launch nav bringup.launch.py layers:=drive', 'vim ros2 launch', 'ros2 launch',
                     'bash -c ros2 launch nav bringup.launch.py layers:=drive', 'ros2 topic echo /x', ''):
            self.assertEqual([n for n, s in found.items() if stacks.runs(s, found, args)], [], args)

    def test_a_stacks_program_counts_under_any_launch_but_its_other_owners(self):
        from unittest import mock
        from astro import config, stacks
        with mock.patch.object(config, 'find'), mock.patch.object(config, 'load_yaml', return_value=self.LAYERS):
            found = stacks.parse({'stacks_file': 'nav/layers.yaml'})
        for launch, whose, rows in (
                ('nav bringup.launch.py layers:=drive', 'drive', ['7 INT']),                   # its own: listed once
                ('mine all.launch.py', 'drive', ['7 INT']),                                    # the launch ends it
                ('nav mapping.launch.py', 'drive', ['7 INT']),
                ('nav mapping.launch.py', 'drive,mapping', []), ('nav mapping.launch.py', 'mapping', []),
                (None, 'drive,mapping', ['8 TERM'])):
            lines = [f'astro-proc 7 python3 /opt/ros2 launch {launch}'] if launch else []
            lines += [f'astro-prog 8 {7 if launch else "-"} {whose} /ws/lib/p/x', 'astro-looked']
            got, unsure = stacks.left_over(found['drive'], found, lines)
            self.assertEqual(([f'{pid} {by}' for pid, _, by in got], unsure), (rows, []), (launch, whose))

    def test_a_command_does_not_start_beside_a_conflict_that_was_started_by_hand(self):
        import contextlib
        import io
        from unittest import mock
        from astro import stacks
        for world, left, code in (({}, ['drive'], 1), ({}, [], 0), ({'drive': 'L drive'}, [], 0),
                                  ({'drive': 'L drive'}, ['drive'], 1)):
            patches, calls = self.boat(dict(world), hand={n: [('7', 'x', 'INT')] for n in left})
            out = io.StringIO()
            with patches, contextlib.redirect_stdout(out), \
                    mock.patch.object(stacks, 'stop_stacks', return_value=left) as stopped:
                got = stacks.ensure(mock.Mock(astro=self.BOAT), '/d', 'thrusters', ['localization'], ['drive'])
            self.assertEqual(got, code, (world, left))
            self.assertEqual(stopped.called, bool(world or left))
            self.assertEqual('thrusters not started: drive may still run' in out.getvalue(), bool(code))
            self.assertEqual(any(verb == 'START' for verb, *_ in calls), not code)    # nothing starts either

    def test_a_command_does_not_start_beside_a_conflicts_programs_or_when_it_could_not_look(self):
        import contextlib
        import io
        from unittest import mock
        from astro import stacks
        prog = 'astro-prog 56 lost {} /ws/lib/p/thruster --ros-args'
        for lines, code, words in (
                (['astro-looked'], 0, ''),
                ([prog.format('drive'), 'astro-looked'], 1, 'STILL RUNNING'),                 # its launch was killed
                ([prog.format('navigation'), 'astro-looked'], 0, ''),
                ([prog.format('-'), 'astro-looked'], 1, 'NOT CHECKED'),
                ([], 1, 'NOT CHECKED'),                                                       # could not look
                (None, 1, 'unreachable')):
            def run_on(robot, stack, script, *a, **kw):
                return 0, [] if lines is None else ['astro-ps drive down', 'astro-stack down'] + lines
            out = io.StringIO()
            with mock.patch.object(stacks, 'run_on', side_effect=run_on), \
                    mock.patch.object(stacks, 'host_of', return_value='boat'), mock.patch.object(stacks.log, 'write'), \
                    contextlib.redirect_stdout(out):
                got = stacks.ensure(mock.Mock(astro=self.BOAT, is_sim=False, instance=0), '/d', 'thrusters', [], ['drive'])
            self.assertEqual(got, code, lines)
            self.assertIn(words, out.getvalue())
            self.assertEqual('thrusters not started: drive may still run' in out.getvalue(), bool(code))

    def test_up_neither_uses_nor_doubles_a_hand_started_stack_that_gives_nothing(self):
        import contextlib
        import io
        from unittest import mock
        from astro import stacks
        robot = mock.Mock(astro=self.BOAT)
        launch, program = [('7', 'ros2 launch x', 'INT')], [('8', '/ws/lib/p/thruster --ros-args', 'TERM')]
        for run in (lambda: stacks.up(robot, '/d', ['drive'], []), lambda: stacks.ensure(robot, '/d', 'move', ['drive'])):
            for left, kill in ((launch, 'kill -INT 7'), (program, 'kill -TERM 8')):
                for publishes in (False, True):
                    world = self.all_up()
                    del world['drive']
                    patches, calls = self.boat(world, outside={'drive': 'external'} if publishes else {}, hand={'drive': left})
                    out = io.StringIO()
                    with patches, contextlib.redirect_stdout(out):
                        self.assertEqual(run(), 0 if publishes else 1, out.getvalue())
                    self.assertEqual([c for c in calls if c[0] != 'other'], [])               # nothing started or stopped
                    self.assertEqual('already running (started outside astro)' in out.getvalue(), publishes)
                    self.assertEqual(kill in out.getvalue() and 'gives none of /pwm' in out.getvalue(), not publishes)
                    self.assertNotIn('starting drive', out.getvalue())
        world = self.all_up()
        del world['drive']
        patches, calls = self.boat(world, hand={'drive': launch})
        with patches, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(stacks.up(robot, '/d', ['drive'], [], force=True), 0)
        self.assertIn(('START', 'drive', 'L drive'), calls)

    def test_programs_are_told_apart_by_the_launch_files_that_name_them(self):
        import tempfile
        from astro import look
        with tempfile.TemporaryDirectory() as tmp:
            install, proc = Path(tmp, 'ws/install'), Path(tmp, 'proc')
            for name, text in (
                    ('share/hw/launch/drive.launch.py', "PACKAGE = 'hw'\n[Node(package=PACKAGE, executable='pwm'), 'mux']"),
                    ('share/nav/launch/nav.launch.py', "from nav.servers import S\n['mgr', 'manager', 'mgr_nav', '/launch/sub.launch.py']"),
                    ('share/nav/launch/sub.launch.py', "Node(package='maps', executable='slam')"),
                    ('share/nav/launch/see.launch.py', "['mgr', 'manager', 'mgr_see']"),
                    ('lib/python3.12/site-packages/nav/servers.py', "S = [('plan', 'planner')]")):
                Path(install, name).parent.mkdir(parents=True, exist_ok=True)
                Path(install, name).write_text(text)

            def process(pid, args, parent=1, group=500, session=500, cgroup='0::/'):
                Path(proc, str(pid)).mkdir(parents=True)
                Path(proc, str(pid), 'stat').write_text(f'{pid} (a) b) S {parent} {group} {session} 0 0')
                Path(proc, str(pid), 'cmdline').write_bytes(args.replace(' ', '\0').encode() + b'\0')
                Path(proc, str(pid), 'cgroup').write_text(cgroup)
            lib, ros, bash = f'{install}/lib', ' --ros-args -r __node:=x', 'python3 /opt/ros/bin/ros2'
            process(1, 'init', 0, 1, 1)
            process(20, 'bash', 1, 20, 20)
            process(21, f'python3 {lib}/hw/pwm{ros}')                                 # its launch was killed
            process(22, f'{lib}/hw/mux', 20, 22, 20)                                  # typed as a single program
            process(30, f'{bash} run hw bench', 20, 30, 20)                           # the bench tool of the same package
            process(31, f'python3 {lib}/hw/bench', 30, 30, 20)
            process(32, f'python3 {lib}/hw/bench wiring')                             # and one that lost its ros2 run
            process(40, f'{bash} launch other its.launch.py', 20, 40, 20)
            process(41, f'{lib}/plan/planner{ros}', 40, 40, 20)                       # named in a module it imports
            process(42, f'{lib}/other/thing{ros}', 40, 40, 20)                        # its launch lives
            process(50, f'{lib}/maps/slam{ros}')                                      # in a launch file it includes
            process(51, f'{lib}/mgr/manager --ros-args -r __node:=mgr_see')           # two stacks start this one
            process(52, f'{lib}/other/thing{ros}')
            process(60, f'{lib}/hw/pwm{ros}', cgroup='0::/../docker-' + 'a' * 64 + '.scope')    # another container's
            process(70, f'{lib}/hw/pwm{ros}', 69, 69, 69)                             # astro's own
            process('self', 'python3 -', 20, 20, 20)
            launches = {'drive': ['hw/drive.launch.py'], 'nav': ['nav/nav.launch.py'], 'see': ['nav/see.launch.py'],
                        'gone': ['no/such.launch.py']}
            got = look.look({69}, ['L drive'], launches, str(proc))
            self.assertEqual([' '.join(row.split()[:4]) for row in got if row.startswith('astro-prog')],
                             ['astro-prog 21 lost drive', 'astro-prog 22 - drive', 'astro-prog 41 40 nav',
                              'astro-prog 50 lost nav', 'astro-prog 51 lost see', 'astro-prog 52 lost -'])
            self.assertEqual([row.split()[1] for row in got if row.startswith('astro-proc')], ['40'])
            self.assertEqual(got[-1], 'astro-looked')

    def test_down_names_a_program_whose_launch_was_killed(self):
        import contextlib
        import io
        import subprocess
        import tempfile
        from unittest import mock
        from astro import stacks
        with tempfile.TemporaryDirectory() as tmp:
            for name, text in (('share/hw_x/launch/d.launch.py', "Node(package='hw_x', executable='pwm')"),
                               ('lib/hw_x/pwm', 'import time; time.sleep(60)'), ('lib/hw_x/bench', 'import time; time.sleep(60)')):
                Path(tmp, 'install', name).parent.mkdir(parents=True, exist_ok=True)
                Path(tmp, 'install', name).write_text(text)
            section = {'data': f'{tmp}/data', 'stacks': {
                'drive': {'host': 'boat', 'run': 'ros2 launch hw_x d.launch.py'},
                'map': {'host': 'boat', 'run': 'ros2 launch hw_x m.launch.py'}}}

            def run_on(robot, stack, script, *a, **kw):
                done = subprocess.run(['bash', '-c', script], capture_output=True, text=True, timeout=60,
                                      env=dict(os.environ, ROS_WS=tmp))
                return done.returncode, done.stdout.splitlines()

            def down(name):
                out = io.StringIO()
                with mock.patch.object(stacks, 'run_on', side_effect=run_on), contextlib.redirect_stdout(out), \
                        mock.patch.object(stacks, 'host_of', return_value='boat'), mock.patch.object(stacks.log, 'write'):
                    return stacks.down(mock.Mock(astro=section, is_sim=False, instance=0), tmp, [name]), out.getvalue()
            pids = []
            try:
                for name, code, words in (('bench', 0, 'drive  down  boat'), ('pwm', 1, 'drive  STILL RUNNING  boat')):
                    # the shell that starts it ends at once, as a killed launch
                    done = subprocess.run(['setsid', 'bash', '-c', f'python3 "$0" --args > /dev/null 2>&1 & echo $!',
                                           f'{tmp}/install/lib/hw_x/{name}'], capture_output=True, text=True, timeout=30)
                    pids.append(int(done.stdout))
                    time.sleep(0.5)
                    got = down('drive')
                    self.assertEqual((got[0], words in got[1]), (code, True), got[1])
                self.assertIn(f'kill -TERM {pids[1]}\n', got[1])
                self.assertEqual(down('map')[0], 0)                       # another stack's program
            finally:
                for pid in pids:
                    os.kill(pid, 9)

    def test_a_restart_for_an_option_keeps_what_needs_it_up_with_its_options(self):
        import contextlib
        import io
        from unittest import mock
        from astro import stacks
        robot = mock.Mock(astro=self.BOAT)
        world = self.all_up()        # 17:09 on the boat: navigation on ladder_04, drive without its controller
        patches, calls = self.boat(world)
        out = io.StringIO()
        with patches, contextlib.redirect_stdout(out):
            code = stacks.ensure(robot, '/d', 'trial line', ['localization', 'drive+controller', 'navigation'])
        self.assertEqual(code, 0)
        self.assertEqual([c for c in calls if c[0] != 'other'],
                         [('STOP', 'drive', '-'), ('START', 'drive', 'L drive log:=true controller:=true')])
        self.assertEqual(world, dict(self.all_up(), drive='L drive log:=true controller:=true'))   # nothing else moved
        lines = out.getvalue().splitlines()
        self.assertTrue(lines[0].startswith('restarting drive alone to add controller (trial line needs '
                                            'drive+controller)'), lines)
        world = self.all_up()        # astro up navigation --with ladder_06: the preset changes, nothing else
        patches, calls = self.boat(world)
        with patches, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(stacks.up(robot, '/d', ['navigation'], ['ladder_06']), 0)
        self.assertEqual([c for c in calls if c[0] != 'other'],
                         [('STOP', 'navigation', '-'), ('START', 'navigation', 'L nav preset:=ladder_06')])
        self.assertEqual(stacks.kept(stacks.parse(self.BOAT)['drive'], ['log'], ['controller']), ['log', 'controller'])

    def test_up_again_on_running_stacks_restarts_nothing_and_waits_on_no_probe(self):
        import contextlib
        import io
        import time
        from unittest import mock
        from astro import stacks
        robot = mock.Mock(astro=self.BOAT)
        world = self.all_up()
        patches, calls = self.boat(world, delay=0.3)       # every ssh and probe takes 0.3 s
        out = io.StringIO()
        with patches, contextlib.redirect_stdout(out):
            begin = time.monotonic()
            code = stacks.up(robot, '/d', ['navigation'], ['ladder_04'])
            took = time.monotonic() - begin
            guarded = stacks.clock.guard.called
        self.assertEqual(code, 0)
        self.assertEqual(calls, [])                         # no start, stop, probe or log tail
        self.assertFalse(guarded)                           # nothing starts: no clock check either
        self.assertLess(took, 0.3)                          # the state check only (stubbed here)
        self.assertEqual(world, self.all_up())
        lines = out.getvalue().splitlines()
        self.assertEqual(len(lines), 6)
        self.assertTrue(all(' up ' in l and 'already running' in l for l in lines), lines)
        self.assertIn('already running with ladder_04', '\n'.join(lines))

    def test_a_start_that_fails_while_a_copy_runs_elsewhere_uses_that_copy(self):
        import contextlib
        import io
        from unittest import mock
        from astro import stacks
        robot = mock.Mock(astro=self.BOAT)
        world = self.all_up()
        del world['perception'], world['navigation']
        # perception's own copy is down, its hand-started one was missed by the first listing, so astro starts
        # its own, which exits (the other holds the camera): that copy is used and navigation still starts
        patches, calls = self.boat(world, outside={'perception': 'external'}, start_fails=['perception'])
        out = io.StringIO()
        with patches, mock.patch.object(stacks, 'outside_all', return_value={}), contextlib.redirect_stdout(out):
            code = stacks.up(robot, '/d', ['navigation'], ['ladder_04'], force=True)
        self.assertEqual(code, 0, out.getvalue())
        self.assertIn('perception already running (started outside astro); using it (astro\'s own start: not running)',
                      out.getvalue().splitlines())
        self.assertEqual(world['navigation'], 'L nav preset:=ladder_04')
        world = self.all_up()                               # no copy elsewhere: it fails and stops navigation
        del world['perception'], world['navigation']
        patches, calls = self.boat(world, start_fails=['perception'])
        out = io.StringIO()
        with patches, contextlib.redirect_stdout(out):
            self.assertEqual(stacks.up(robot, '/d', ['navigation'], ['ladder_04']), 1)
        self.assertNotIn('navigation', world)
        self.assertIn('stopping here: navigation need perception (astro logs perception)', out.getvalue().splitlines())

    def test_a_commands_needs_give_each_stack_only_its_own_options(self):
        import contextlib
        import io
        from unittest import mock
        from astro import stacks
        robot = mock.Mock(astro=self.BOAT)
        world = dict(self.all_up(), drive='L drive controller:=true')   # 17:20: trial line with the Jetson's
        del world['sensors@cam']                                        # sensors not astro's own
        patches, calls = self.boat(world)
        out = io.StringIO()
        with patches, contextlib.redirect_stdout(out):     # was: --with controller: no chosen stack has that option
            code = stacks.ensure(robot, '/d', 'trial line', ['localization', 'drive+controller', 'navigation'])
        self.assertEqual(code, 0, out.getvalue())
        self.assertEqual([c for c in calls if c[0] != 'other'], [('START', 'sensors@cam', 'L sensors')])
        world = dict(self.all_up(), drive='L drive controller:=true')   # the same, started there by hand: the
        del world['sensors@cam']                                        # process check finds it, nothing starts
        patches, calls = self.boat(world, outside={'sensors@cam': 'external'},
                                   hand={'sensors@cam': [('7', 'L sensors', 'INT')]})
        out = io.StringIO()
        with patches, contextlib.redirect_stdout(out):
            self.assertEqual(stacks.ensure(robot, '/d', 'trial line', ['localization', 'drive+controller',
                                                                       'navigation']), 0)
        self.assertEqual(calls, [])
        self.assertEqual(out.getvalue().splitlines(), ['sensors@cam already running (started outside astro); using it'])

    def test_a_copy_started_by_hand_with_the_run_line_is_found_by_its_process(self):
        import subprocess
        from astro import stacks
        line = 'ros2 launch astro_test_pkg_x bringup.launch.py layers:=s'
        check = stacks.prelude('/nonexistent') + stacks.look_script([line])
        def sh(script):
            return subprocess.run(['bash', '-c', script], capture_output=True, text=True, timeout=30).stdout
        def hits():
            return [args for _, args in stacks.looked(sh(check).splitlines()) if 'astro_test_pkg_x' in args]
        self.assertEqual(hits(), [])                        # its own command line holds the line: not a match
        copy = subprocess.Popen(['bash', '-c', f'exec -a "/opt/ros/bin/{line} role:=h" sleep 30'])
        try:
            for _ in range(50):
                if hits():
                    break
                time.sleep(0.05)
            self.assertEqual(hits(), [f'/opt/ros/bin/{line} role:=h 30'])
            self.assertIsNone(stacks.looked(sh('PATH=/nonexistent\n' + check).splitlines()))    # it could not look
        finally:
            copy.kill()
            copy.wait()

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
        with mock.patch.object(stacks, 'states_and_hand', return_value=(states, {})), \
                mock.patch.object(stacks, 'outside_all', side_effect=self.by_outside), \
                mock.patch.object(stacks, 'outside', side_effect=lambda v, s: where[s.name]), \
                mock.patch.object(stacks, 'up', return_value=0) as up, contextlib.redirect_stdout(out):
            self.assertEqual(stacks.ensure(robot, '/d', 'trial', ['drive']), 0)
        self.assertEqual(out.getvalue().splitlines(), ['sensors already running (started outside astro); using it',
                                                       'starting drive (needed by trial)'])
        up.assert_called_once_with(robot, '/d', ['drive'], {'drive': []}, by='trial',
                                   seen={'sensors': 'external', 'drive': 'down'})
        out = io.StringIO()                                 # astro up refuses it unless --force
        with mock.patch.object(stacks, 'outside_all', side_effect=self.by_outside), \
                mock.patch.object(stacks, 'outside', return_value=('external', hand, [])), \
                mock.patch.object(stacks, 'states_and_hand', return_value=({'sensors': (False, {})}, {})), \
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
        with mock.patch.object(stacks, 'outside_all', side_effect=self.by_outside), \
                mock.patch.object(stacks, 'outside', side_effect=lambda v, s: next(drive) if s.name == 'drive'
                               else ('external', hand, [])), \
                mock.patch.object(stacks, 'states_and_hand', return_value=({'sensors': (False, {}), 'drive': (False, {})}, {})), \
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
        with mock.patch.object(stacks, 'outside_all', side_effect=self.by_outside), \
                mock.patch.object(stacks, 'outside', side_effect=lambda v, s: ('up', hand, []) if s.name == 'drive'
                               else ('external', hand, [])), \
                mock.patch.object(stacks, 'states_and_hand', return_value=({'drive': (True, {})}, {})), \
                mock.patch.object(stacks, 'run_on', return_value=(0, ['astro-stack started'])) as run_on, \
                mock.patch.object(stacks, 'host_of', return_value='h'), mock.patch.object(stacks, 'clean_shm'), \
                mock.patch.object(stacks, 'probe', return_value={'/odom': 9.0}), \
                mock.patch.object(stacks.clock, 'guard', return_value=True), \
                mock.patch.object(stacks.log, 'write'), contextlib.redirect_stdout(out):
            self.assertEqual(stacks.up(robot, '/d', ['drive'], ['controller']), 0)
        self.assertIn('restarting drive alone to add controller; starts with controller, what needs it keeps running',
                      out.getvalue().splitlines())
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
            with mock.patch.object(stacks, 'outside_all', side_effect=self.by_outside), \
                    mock.patch.object(stacks, 'outside', return_value=('down', {}, [])), \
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
                self.assertTrue(any(l.startswith('camera   up      camera  /points 30Hz') for l in lines))    # the other host's stack still came up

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

        def answer(at, sources=synced, sudo=True, boat_clock=False):
            return clock.parse([f'astro-clock {1000 + at}'] + sources + (['astro-boat-clock'] if boat_clock else [])
                               + (['astro-sudo'] if sudo else []), {0: 1000})
        cases = {   # name: (the hosts' answers, up's exit code, lines)
            'in range': ({'main': answer(0.3), 'cam': answer(0.9), '': answer(0)}, 0, []),
            'too far': ({'main': answer(0), 'cam': answer(-29967723, sudo=False), '': answer(0)}, 1,
                        ['clock: cam is -346 d 20 h from main (more than 1 s); fix: on cam (no passwordless sudo), '
                         'as its owner: sudo chronyc makestep, or setup.linux.sh --components clock',
                         'not starting: stacks on hosts whose clocks differ stamp their data wrongly (astro clock shows all)']),
            'boat-clock keeps it': ({'main': answer(0), 'cam': answer(-90, sudo=False, boat_clock=True), '': answer(0)}, 1,
                                    ['clock: cam is -90.0 s from main (more than 1 s); fix: none needed within a minute, unless '
                                     'something records or drives there; /usr/local/sbin/boat-clock status on cam says what it '
                                     'waits for. Without internet or the shore laptop: astro clock --fix',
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
                mock.patch.object(stacks, 'states_and_hand', return_value=({}, {})), \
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
                    ready = rec.start(robot, ['lean', 'still'], wait=False)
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
            for tool in ('bash', 'mkdir', 'date', 'cat', 'ps', 'tr', 'setsid', 'sleep', 'tail', 'sed', 'rm', 'tee', 'grep', 'python3'):
                (bin_dir / tool).symlink_to(shutil.which(tool))
            data, env = repr(tmp), {'PATH': str(bin_dir), 'HOME': tmp}
            def sh(script):
                return subprocess.run(['bash', '-c', script], env=env, capture_output=True, text=True, timeout=30).stdout
            self.assertIn('astro-stack started', sh(stacks.start_script('s', 'echo hi; sleep 30', data)))
            self.assertIn('astro-stack running', sh(stacks.start_script('s', 'echo hi; sleep 30', data)))
            pid = Path(tmp, 'stacks', 's.pid')             # the clock stepped back 1000 s since (astro clock --fix)
            p, t, l = pid.read_text().split()
            pid.write_text(f'{p} {int(t) + 1000} {l}\n')
            self.assertIn('astro-stack running', sh(stacks.start_script('s', 'echo hi; sleep 30', data)))
            self.assertIn('astro-ps s up', sh(stacks.ps_script(['s'], data)))
            self.assertIn('astro-stack stopped', sh(stacks.stop_script('s', data)))  # SIGINT reaches it
            self.assertIn('astro-ps s down', sh(stacks.ps_script(['s'], data)))
            # down's light shell in an older container has no ASTRO_DATA, up's full one has: both use one place
            root = stacks.data_expr({})
            env.update(ROS_WS=tmp, ASTRO_DATA=f'{tmp}/bags')
            self.assertIn('astro-stack started', sh(stacks.start_script('s', 'sleep 30', root)))
            del env['ASTRO_DATA']
            self.assertIn('astro-stack stopped', sh(stacks.stop_script('s', root)))
            # what runs the line with no pid file is named, and never another stack's own copy of a longer line
            line = f'sleep 31.{os.getpid()}'
            def found(out):                                # (a real ros2 launch may run here meanwhile)
                return [pid for pid, args in stacks.looked(out.splitlines()) if line in args]
            self.assertEqual(found(sh(stacks.stop_script('s', data, stacks.look_script([line])))), [])
            hand = subprocess.Popen(['bash', '-c', f'{line} 0; :'], start_new_session=True)
            try:
                out = sh(stacks.stop_script('s', data, stacks.look_script([line])))
                self.assertIn('astro-stack down', out)
                self.assertIn(str(hand.pid), found(out))
                self.assertIn('astro-stack started', sh(stacks.start_script('s', line, data)))
                out = sh(stacks.stop_script('s', data, stacks.look_script([line])))   # astro's own is stopped, the other one named
                self.assertIn('astro-stack stopped', out)
                self.assertIn(str(hand.pid), found(out))
            finally:
                os.killpg(hand.pid, 9)
                hand.wait()
            self.assertIn('astro-stack started', sh(stacks.start_script('long', line + ' 0', data)))
            out = sh(stacks.stop_script('s', data, stacks.look_script([line])))
            self.assertEqual((out.split('\n')[0], found(out)), ('astro-stack down', []))
            self.assertEqual(sh(stacks.stop_script('long', data, stacks.look_script([line + ' 0']))).split()[:2], ['astro-stack', 'stopped'])
            out = sh(stacks.start_script('bad', 'echo boom; exit 3', data))
            self.assertIn('astro-stack exited', out)
            self.assertIn('astro-log boom', out)


if __name__ == '__main__':
    unittest.main()
