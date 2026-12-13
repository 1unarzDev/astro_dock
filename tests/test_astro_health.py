"""astro status subsystem rows (health.judge / pick / text), without ROS."""
import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace as NS

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
from astro import health  # noqa: E402


def state(last=None, hz=0.0, pubs=1, age=0.1):
    return {'last': last, 'hz': hz, 'pubs': pubs, 'age': age}


class Judge(unittest.TestCase):
    def test_off_fail_warn_ok_by_rate(self):
        item = {'name': 'camera', 'group': 'sensors', 'topic': '/c', 'hz': 10}
        self.assertEqual(health.judge(item, state(pubs=0))['state'], 'off')
        self.assertEqual(health.judge(item, state())['state'], 'fail')
        self.assertEqual(health.judge(item, state(NS(), hz=4))['state'], 'fail')
        self.assertEqual(health.judge(item, state(NS(), hz=8))['state'], 'warn')
        self.assertEqual(health.judge(item, state(NS(), hz=15))['state'], 'ok')

    def test_json_fields_and_warn_rule(self):
        item = {'name': 'heading', 'group': 'localization', 'topic': '/h', 'hz': 0, 'json': True,
                'show': ['trusted', 'field_ratio'], 'warn': {'trusted': False}}
        msg = NS(data=json.dumps({'trusted': False, 'field_ratio': 2.4, 'reason': 'field'}))
        row = health.judge(item, state(msg))
        self.assertEqual(row['state'], 'warn')
        self.assertEqual(row['why'], 'trusted=False')
        self.assertEqual(row['fields'], {'trusted': False, 'field_ratio': 2.4})

    def test_fail_rule_beats_ok_rate_and_len(self):
        item = {'name': 'gps', 'group': 'sensors', 'topic': '/g', 'hz': 1, 'show': ['fix_type', 'len(sats)'],
                'fail': {'fix_type': [0, 1]}}
        row = health.judge(item, state(NS(fix_type=1, sats=[1, 2, 3]), hz=5))
        self.assertEqual((row['state'], row['fields']['len(sats)']), ('fail', 3))

    def test_stale(self):
        item = {'name': 'rtk', 'group': 'sensors', 'topic': '/r', 'hz': 0, 'stale_s': 30}
        self.assertEqual(health.judge(item, state(NS(), age=99))['state'], 'warn')

    def test_text_groups_and_filter(self):
        rows = {'camera': {'group': 'sensors', 'state': 'ok', 'why': '', 'hz': 15.0, 'fields': {}},
                'task': {'group': 'task', 'state': 'off', 'why': 'nothing publishes', 'hz': 0, 'fields': {}}}
        lines = health.text(rows)
        self.assertEqual(lines[0], 'sensors')
        self.assertIn('task', lines)
        self.assertEqual(health.text(rows, only=['task'])[0], 'task')
        self.assertEqual(health.worst(rows), 'ok')


if __name__ == '__main__':
    unittest.main()
