"""The day plan (tools/astro/plan.py) and the readable status rows (health.render, sim rows)."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))

from astro import health, plan  # noqa: E402

STAGES = [
    {'name': 'bring up', 'run': 'astro up', 'also': [], 'moves': False, 'sim': True, 'done': {'rows': ['odom']}},
    {'name': 'check', 'run': 'astro estop', 'also': [], 'moves': False, 'sim': True},
    {'name': 'gps', 'run': 'astro rtk base', 'also': [], 'moves': False, 'sim': False, 'done': {'rows': ['rtk']}},
    {'name': 'record', 'run': 'astro rec start', 'also': [], 'moves': False, 'sim': True, 'done': {'rec': True}},
    {'name': 'drive', 'run': 'astro task', 'also': [], 'moves': True, 'sim': True, 'done': {'log': 'cmd +task'}},
]
OK = {'odom': {'state': 'ok', 'why': ''}, 'rtk': {'state': 'off', 'why': 'nothing publishes'}}


class Plan(unittest.TestCase):
    def test_first_undone_tracked_stage_is_now(self):
        items = plan.progress(STAGES, OK, rec_on=False, log_lines=[])
        self.assertEqual([i['state'] for i in items], ['done', 'free', 'now', 'todo', 'todo'])
        self.assertIn('rtk is off', items[2]['why'])

    def test_sim_skips_and_moves_marker(self):
        items = plan.progress(STAGES, OK, rec_on=True, log_lines=[], is_sim=True)
        self.assertEqual(items[2]['state'], 'skip')
        self.assertEqual(items[4]['state'], 'now')
        self.assertIn(plan.MOVES, plan.line(items))
        self.assertIn('2 of 3 done', plan.line(items))

    def test_log_and_all_done(self):
        items = plan.progress(STAGES, dict(OK, rtk={'state': 'ok', 'why': ''}), rec_on=True,
                              log_lines=['12:00:00  cmd     task -> logs/task-1.log'])
        self.assertEqual(plan.line(items), f'{plan.TICK} all 4 tracked stages done')
        self.assertEqual(len(plan.checklist(items)), len(STAGES) + 1)


class Rows(unittest.TestCase):
    def test_render_drops_empty_parts_and_filters(self):
        text = health.render('{task} {status} · {phase} · {elapsed|mmss} · e-stop {e|map:True=LATCHED,False=clear}',
                             {'task': 'nav_channel', 'status': 'RUNNING', 'phase': None, 'elapsed': 75.0, 'e': False})
        self.assertEqual(text, 'nav_channel RUNNING · 1:15 · e-stop clear')

    def test_sim_row_and_nested_fail_rule(self):
        item = {'name': 'imu', 'group': 's', 'topic': '/imu', 'hz': 20, 'sim': False}
        row = health.judge(item, {'pubs': 0, 'hz': 0, 'last': None, 'age': 0}, sim=True)
        self.assertEqual((row['state'], row['why']), ('off', 'not in the sim'))
        self.assertEqual(health.judge(item, {'pubs': 0, 'hz': 0, 'last': None, 'age': 0})['why'], 'nothing publishes')

        class Msg:
            data = '{"power": "on", "estop": {"enabled": true, "latched": true, "cause": "key"}}'
        item = {'name': 'thrusters', 'group': 'd', 'topic': '/t', 'hz': 0, 'json': True,
                'format': 'power {power} · e-stop {estop.latched|map:True=LATCHED,False=clear} {estop.cause}',
                'fail': {'estop.latched': True}}
        row = health.judge(item, {'pubs': 1, 'hz': 1, 'last': Msg(), 'age': 0})
        self.assertEqual(row['state'], 'fail')
        self.assertEqual(row['text'], 'power on · e-stop LATCHED key')


if __name__ == '__main__':
    unittest.main()
