"""Subsystem health for `astro status`: one row per subsystem (camera, lidar, GPS, heading, EKF, detections,
Nav2, the task ...), each ok / warn / fail / off with the reason and a few live fields.

What the subsystems are is the team's: `astro.status_file: PKG/FILE.yaml` (package-relative; default:
status.yaml beside astro.stacks_file) names a file

    items:
      - {name: camera, group: sensors, topic: /front_camera/camera_info, hz: 10}
      - {name: heading, group: localization, topic: /localization/heading_guard, json: true,
         show: [trusted, reason, field_ratio], warn: {trusted: false}}

`hz`: the rate below which the row warns (fails under half of it; 0 = any message is enough, for latched or
event topics). `show`: fields to print, dotted paths into the message (or into its JSON with `json: true`);
`len(PATH)` counts a list. `warn` / `fail`: {path: value or [values]}; a match sets that state with the
path as the reason. `stale_s`: a latched or slow topic older than this warns.

One Sampler (one ROS node) serves a one-shot page (discover, then one rate window) and `--watch` (the same
node, a sliding window, about one redraw a second): no new participant per redraw.
"""
import json
import math
import time
from collections import deque
from pathlib import Path

from . import config

ORDER = ('ok', 'warn', 'fail', 'off')


def load(robot):
    """The status file's items ([] when the profile names none)."""
    section = getattr(robot, 'astro', None) or {}
    name = section.get('status_file')
    if not name and section.get('stacks_file'):      # by default: status.yaml beside the team's stacks file
        name = str(Path(section['stacks_file']).with_name('status.yaml'))
        try:
            config.find(name)
        except (config.Error, OSError):
            return []
    if not name:
        return []
    path = config.find(name)
    data = config.load_yaml(path) or {}
    items = data.get('items') or []
    for item in items:
        item.setdefault('group', 'other')
        item.setdefault('hz', 0)
    return items


def pick(value, path):
    """The field at dotted PATH of a message or dict; len(PATH) counts; None when absent."""
    counting = path.startswith('len(') and path.endswith(')')
    if counting:
        path = path[4:-1]
    for part in path.split('.') if path else []:
        if isinstance(value, dict):
            value = value.get(part)
        elif isinstance(value, (list, tuple)) and part.isdigit():
            value = value[int(part)] if int(part) < len(value) else None
        else:
            value = getattr(value, part, None)
        if value is None:
            return None
    if counting:
        try:
            return len(value)
        except TypeError:
            return None
    return value


def plain(value):
    if isinstance(value, float):
        return round(value, 3) if math.isfinite(value) else None
    if isinstance(value, (str, int, bool)) or value is None:
        return value
    if isinstance(value, (list, tuple)):
        return [plain(v) for v in value][:8]
    if isinstance(value, dict):
        return {k: plain(v) for k, v in list(value.items())[:12]}
    return str(value)[:60]


def matches(fields, rule):
    """(path) of the first rule entry FIELDS match, else None."""
    for path, want in (rule or {}).items():
        have = fields.get(path)
        if have in (want if isinstance(want, list) else [want]):
            return path
    return None


def judge(item, topic_state):
    """The row for ITEM from its topic's state {pubs, hz, last, age}."""
    row = {'group': item['group'], 'topic': item['topic'], 'state': 'ok', 'why': '', 'hz': topic_state['hz'],
           'fields': {}}
    last, pubs, hz, want = topic_state['last'], topic_state['pubs'], topic_state['hz'], float(item['hz'] or 0)
    if last is not None:
        msg = last
        if item.get('json'):
            try:
                msg = json.loads(getattr(last, 'data', '') or 'null')
            except ValueError:
                msg = {}
        paths = list(item.get('show') or [])
        paths += [p for rule in ('warn', 'fail') for p in (item.get(rule) or {}) if p not in paths]
        row['fields'] = {p: plain(pick(msg, p)) for p in paths}
    if not pubs and last is None:
        row.update(state='off', why='nothing publishes')
    elif last is None:
        row.update(state='fail', why='publisher but no message')
    elif want and hz < want / 2:
        row.update(state='fail', why=f'{hz:g} Hz < {want / 2:g}')
    elif want and hz < want:
        row.update(state='warn', why=f'{hz:g} Hz < {want:g}')
    elif item.get('stale_s') and topic_state['age'] > float(item['stale_s']):
        row.update(state='warn', why=f'last message {topic_state["age"]:.0f} s ago')
    if row['state'] in ('ok', 'warn') and last is not None:
        bad = matches(row['fields'], item.get('fail'))
        if bad:
            row.update(state='fail', why=f'{bad}={row["fields"].get(bad)}')
        elif row['state'] == 'ok':
            bad = matches(row['fields'], item.get('warn'))
            if bad:
                row.update(state='warn', why=f'{bad}={row["fields"].get(bad)}')
    shown = item.get('show') or []
    row['fields'] = {k: v for k, v in row['fields'].items() if k in shown or k == row['why'].split('=')[0]}
    return row


class Sampler:
    """One node subscribed to every item's topic; rates over a sliding WINDOW s."""

    def __init__(self, topics, window=2.0):
        import rclpy
        from rclpy.signals import SignalHandlerOptions
        self.rclpy, self.window = rclpy, window
        if not rclpy.ok():
            rclpy.init(signal_handler_options=SignalHandlerOptions.NO)
        self.node = rclpy.create_node('astro_health')
        self.topics = list(dict.fromkeys(topics))
        self.times = {t: deque() for t in self.topics}
        self.last, self.last_at, self.subscribed = {}, {}, set()
        self.started = time.monotonic()

    def _qos(self, topic):
        from rclpy.qos import DurabilityPolicy, QoSProfile, ReliabilityPolicy
        infos = self.node.get_publishers_info_by_topic(topic)
        reliable = bool(infos) and all(i.qos_profile.reliability == ReliabilityPolicy.RELIABLE for i in infos)
        latched = bool(infos) and all(i.qos_profile.durability == DurabilityPolicy.TRANSIENT_LOCAL for i in infos)
        return QoSProfile(depth=5, reliability=ReliabilityPolicy.RELIABLE if reliable else ReliabilityPolicy.BEST_EFFORT,
                          durability=DurabilityPolicy.TRANSIENT_LOCAL if latched else DurabilityPolicy.VOLATILE)

    def _heard(self, topic, msg):
        now = time.monotonic()
        self.times[topic].append(now)
        self.last[topic], self.last_at[topic] = msg, now

    def _subscribe(self):
        from rosidl_runtime_py.utilities import get_message
        types = dict(self.node.get_topic_names_and_types())
        for topic in self.topics:
            if topic in types and topic not in self.subscribed and self.node.get_publishers_info_by_topic(topic):
                self.subscribed.add(topic)
                self.node.create_subscription(get_message(types[topic][0]), topic,
                                              lambda m, t=topic: self._heard(t, m), self._qos(topic))

    def spin(self, seconds):
        end = time.monotonic() + seconds
        next_scan = 0.0
        while time.monotonic() < end:
            if time.monotonic() >= next_scan:
                self._subscribe()
                next_scan = time.monotonic() + 0.5
            self.rclpy.spin_once(self.node, timeout_sec=0.05)

    def settle(self, discover=1.5, cap=4.0):
        """One-shot: discover publishers, then one full window (at most CAP s in all)."""
        self.spin(discover)
        self.spin(min(self.window, max(0.0, cap - discover)))

    def state(self, topic):
        now = time.monotonic()
        q = self.times[topic]
        while q and now - q[0] > self.window:
            q.popleft()
        span = min(self.window, now - self.started)
        hz = round(len(q) / span, 1) if span > 0 else 0.0
        age = now - self.last_at[topic] if topic in self.last_at else float('inf')
        return {'pubs': len(self.node.get_publishers_info_by_topic(topic)), 'hz': hz,
                'last': self.last.get(topic), 'age': age}

    def close(self):
        self.node.destroy_node()
        self.rclpy.try_shutdown()


def rows(items, sampler):
    return {item['name']: judge(item, sampler.state(item['topic'])) for item in items}


def worst(found):
    states = [r['state'] for r in found.values() if r['state'] != 'off']
    return max(states, key=ORDER.index) if states else 'off'


def text(found, colour=False, only=None):
    """Lines: one per subsystem under its group, the state first."""
    paint = {'ok': '32', 'warn': '33', 'fail': '31', 'off': '2'}
    out, group = [], None
    width = max((len(n) for n in found), default=0)
    for name, row in found.items():
        if only and not any(name == o or row['group'] == o or name.startswith(o) for o in only):
            continue
        if row['group'] != group:
            group = row['group']
            out.append(group)
        state = f'{row["state"]:<4}'
        if colour:
            state = f'\033[{paint[row["state"]]}m{state}\033[0m'
        rate = f'{row["hz"]:>5g} Hz' if row['hz'] else '        '
        fields = ' '.join(f'{k.split(".")[-1]}={v}' for k, v in row['fields'].items() if v is not None)
        why = f'  ({row["why"]})' if row['why'] else ''
        out.append(f'  {state} {name:<{width}} {rate}  {fields}{why}'.rstrip())
    return out
