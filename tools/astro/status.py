"""`astro status [--watch]`: one plain-text page - the stacks (host, up/down, uptime, ready rates, log), the ROS nodes, the last message on each topic of the tests
file, the recording, the last log lines and the next test."""
import concurrent.futures
import json
import math
import time

from . import config, health, probe, rec
from .engine import log


def summarize(msg):
    """A short line for any message: Twist/Odometry/String/BatteryState get a shaped one."""
    kind = type(msg).__name__
    if kind == 'Twist':
        return f'x={msg.linear.x:+.2f} y={msg.linear.y:+.2f} wz={msg.angular.z:+.2f}'
    if kind == 'Odometry':
        t, q = msg.twist.twist, msg.pose.pose.orientation
        yaw = math.degrees(math.atan2(2 * (q.w * q.z + q.x * q.y), 1 - 2 * (q.y * q.y + q.z * q.z)))
        return (f'vx={t.linear.x:+.2f} vy={t.linear.y:+.2f} wz={t.angular.z:+.2f} yaw={yaw:.0f}deg '
                f'xy=({msg.pose.pose.position.x:.1f},{msg.pose.pose.position.y:.1f})')
    if kind == 'String':
        try:
            data = json.loads(msg.data)
        except ValueError:
            data = None
        if isinstance(data, dict):       # a JSON state: its short top-level fields
            return ' '.join(f'{k}={json.dumps(v)}' for k, v in data.items()
                            if not k.endswith('_ns') and (not isinstance(v, (dict, list)) or len(json.dumps(v)) < 60))[:160]
        return msg.data.replace('\n', ' ')[:110]
    if kind == 'BatteryState':
        return f'{msg.voltage:.2f} V'
    try:
        from rosidl_runtime_py import message_to_yaml
        text = ' '.join(message_to_yaml(msg).split())
    except ImportError:
        text = str(msg)
    return text[:110]


def sample(topics):
    """(nodes, {topic: summary}): the last message on each topic, '(idle ...)' for one subscribed but silent
    for probe.IDLE_S, '(not published)' for one nobody publishes after probe.DISCOVER_S; done once every topic
    is one of those, at most probe.SAMPLE_S."""
    import rclpy
    from rclpy.signals import SignalHandlerOptions
    from rosidl_runtime_py.utilities import get_message
    rclpy.init(signal_handler_options=SignalHandlerOptions.NO)
    node = rclpy.create_node('astro_status')
    seen = {}
    try:
        from rclpy.qos import DurabilityPolicy, QoSProfile, ReliabilityPolicy
        # Best effort and volatile match every publisher (reliable or not, latched or not).
        qos = QoSProfile(depth=10, reliability=ReliabilityPolicy.BEST_EFFORT, durability=DurabilityPolicy.VOLATILE)
        subscribed, begin = {}, time.monotonic()

        def known(topic, now):
            if topic in seen:
                return True
            if topic in subscribed:
                return now - subscribed[topic] >= probe.IDLE_S
            return now - begin >= probe.DISCOVER_S
        while time.monotonic() - begin < probe.SAMPLE_S:
            types = dict(node.get_topic_names_and_types())
            for topic in topics:
                if topic in types and topic not in subscribed:
                    subscribed[topic] = time.monotonic()
                    node.create_subscription(get_message(types[topic][0]), topic,
                                             lambda m, t=topic: seen.__setitem__(t, summarize(m)), qos)
            rclpy.spin_once(node, timeout_sec=0.1)
            now = time.monotonic()
            if all(known(t, now) for t in topics):
                break
        nodes = sorted(f'{ns.rstrip("/")}/{name}' for name, ns in node.get_node_names_and_namespaces()
                       if name != 'astro_status')
        idle = f'(idle: no message in {probe.IDLE_S:g} s)'
        return nodes, {t: seen.get(t, idle if t in subscribed else '(not published)') for t in topics}
    finally:
        node.destroy_node()
        rclpy.try_shutdown()


def stacks_block(lines):
    """The stacks part of the page (stacks.table lines), or nothing when the robot has no stacks."""
    return ['stacks ' + lines[0]] + ['       ' + line for line in lines[1:]] if lines else []


_SAMPLER = {}


def subsystems(robot, watch=False):
    """{name: row} of the status file's subsystems (health.py), or None without a status file or ROS. WATCH
    keeps one sampler across calls: the first call settles, later ones spin about a second."""
    items = health.load(robot)
    if not items or not config.have_ros():
        return None
    sampler = _SAMPLER.get('s')
    if sampler is None:
        sampler = health.Sampler([i['topic'] for i in items])
        sampler.settle()
        if watch:
            _SAMPLER['s'] = sampler
    else:
        sampler.spin(1.0)
    try:
        return health.rows(items, sampler)
    finally:
        if not watch:
            sampler.close()


def data(robot, rows_next, watch=False):
    """The page as one JSON-able dict (astro status --json)."""
    found = subsystems(robot, watch)
    rec_on = rec.running(robot.data_root())
    return {'robot': robot.name, 'time': time.strftime('%Y-%m-%dT%H:%M:%S%z'), 'data': str(robot.data_root()),
            'overall': health.worst(found) if found else None, 'subsystems': found or {},
            'rec': rec_on[1] if rec_on else None, 'sync': __import__('astro.sync', fromlist=['x']).summary(robot.data_root()), 'log': log.read(robot.data_root())[-6:], 'next': rows_next}


def page(robot, spec, rows_next, lines=6, stack_lines=(), watch=False, only=None):
    """The page; STACK_LINES (lines, or a function giving them) is measured while the topics are sampled."""
    inst = f'  instance {robot.instance}' if getattr(robot, 'is_sim', False) else ''
    out = [f'robot {robot.name}{inst}  data {robot.data_root()}  {time.strftime("%H:%M:%S")}']
    with concurrent.futures.ThreadPoolExecutor(1) as pool:
        stacks = pool.submit(stack_lines) if callable(stack_lines) else None
        live, found = [], subsystems(robot, watch)
        if found is None and config.have_ros() and spec:
            topics = [t for t in dict.fromkeys(spec.topics.values()) if isinstance(t, str)]
            live = sample(topics)
        out += stacks_block(list(stacks.result() if stacks else stack_lines))
    if found:
        import sys
        out += health.text(found, colour=sys.stdout.isatty() and 'NO_COLOR' not in __import__('os').environ,
                           only=only)
    if live:
        nodes, seen = live
        wanted = list(spec.nodes)
        shown = [f'{n} {"up" if n in nodes else "DOWN"}' for n in wanted]
        others = len([n for n in nodes if n not in wanted and not n.split('/')[-1].startswith('_')])
        out.append(f'nodes  {"  ".join(shown + [f"+{others} others"])}')
        width = max(map(len, spec.topics)) if spec.topics else 0
        for name, topic in spec.topics.items():
            out.append(f'  {name:<{width}}  {topic}  {seen.get(topic, "")}')
    elif not found and not config.have_ros():
        out.append('(no ROS here: run astro status in the dev container for the live part)')
    found = rec.running(robot.data_root())
    out.append(f'rec    {found[1] if found else "off"}')
    from . import sync
    synced = sync.summary(robot.data_root())
    if synced:
        out.append(f'sync   {synced}')
    tail = log.read(robot.data_root())[-lines:]
    out.append('log    ' + ('\n       '.join(tail) if tail else '(empty today)'))
    out.append(f'next   {rows_next}')
    return '\n'.join(out)
