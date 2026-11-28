"""Message rates of some topics, measured where they are published. Standalone (no astro imports): `astro up`
and `astro status` send this file as the stdin of `python3 - TIMEOUT WINDOW PID ABSENT TOPIC...` on a stack's
host, and import its timing constants.

Counts each topic's messages for WINDOW s from its own first one, and stops once every topic's answer is
known: its window is over, or it sent nothing within TIMEOUT s (ABSENT s instead, when ABSENT > 0 and it has
no publisher: discovery's time); or once process group PID is gone (0 = none). Prints one line: `astro-rates {"topic": hz, ..., "_dead":
bool, "_pubs": {"topic": [node, ...]}}` (0 for a topic that sent nothing).
`python3 - pubs SETTLE TOPIC...` only lists each topic's publishing nodes (the most seen within SETTLE s of
discovery, sooner once every topic has one): `astro-pubs {"topic": [node, ...]}`."""
import json
import os
import sys
import time

# Every wait of astro's probes, in one place (stacks.py and status.py use these).
# A topic with no publisher this long in has none. Not less: discovery is usually 0.1 s on the topic's own
# host, but a participant started with another one (status runs several) at times takes up to ~5 s.
DISCOVER_S = 5.0
STATUS_TIMEOUT_S = 3.0    # astro status: at most this long for a published ready topic's first message
WINDOW_S = 2.0            # the rate window, for the topics that have sent a message
READY_S = 60.0            # astro up: at most this long for a started stack's ready topics
IDLE_S = 2.5              # astro status's topics: one subscribed this long without a message is idle
SAMPLE_S = 6.0            # astro status's topics: at most this long in all


def alive(pid):
    if not pid:
        return True
    try:
        os.killpg(pid, 0)
        return True
    except OSError:
        return False


def names(node, topic):
    return sorted(('/' + i.node_namespace.strip('/') + '/' + i.node_name).replace('//', '/')
                  for i in node.get_publishers_info_by_topic(topic))


def publishers(topics, settle):
    import rclpy
    from rclpy.signals import SignalHandlerOptions
    rclpy.init(signal_handler_options=SignalHandlerOptions.NO)
    node = rclpy.create_node('astro_probe')
    seen, end = {t: [] for t in topics}, time.monotonic() + settle
    try:
        while time.monotonic() < end:
            for topic in topics:
                found = names(node, topic)
                if len(found) > len(seen[topic]):
                    seen[topic] = found
            if all(seen.values()):        # every topic has one: enough to tell it runs
                break
            rclpy.spin_once(node, timeout_sec=0.1)
        return seen
    finally:
        node.destroy_node()
        rclpy.try_shutdown()


def rates(topics, timeout, window, pid=0, absent=0.0):
    import rclpy
    from rclpy.qos import DurabilityPolicy, QoSProfile, ReliabilityPolicy
    from rclpy.signals import SignalHandlerOptions
    from rosidl_runtime_py.utilities import get_message
    rclpy.init(signal_handler_options=SignalHandlerOptions.NO)
    node = rclpy.create_node('astro_probe')
    counts, first = dict.fromkeys(topics, 0), {}
    # Volatile matches every publisher; reliable when every publisher is (a large message such as a costmap
    # arrives in fragments that best effort drops), else best effort, which matches any.
    def qos_for(topic):
        infos = node.get_publishers_info_by_topic(topic)
        reliable = bool(infos) and all(i.qos_profile.reliability == ReliabilityPolicy.RELIABLE for i in infos)
        return QoSProfile(depth=10, durability=DurabilityPolicy.VOLATILE, reliability=ReliabilityPolicy.RELIABLE
                          if reliable else ReliabilityPolicy.BEST_EFFORT)

    def heard(topic):                # each topic's window starts at its own first message
        now = time.monotonic()
        if topic not in first:
            first[topic] = now
        elif now - first[topic] <= window:
            counts[topic] += 1
    subscribed, begin, dead = set(), time.monotonic(), False

    def known(topic, now):           # its window is over, it never spoke in time, or it has no publisher
        if topic in first:
            return now - first[topic] >= window
        if node.get_publishers_info_by_topic(topic):
            return now - begin >= timeout
        return now - begin >= (absent or timeout)
    try:
        while time.monotonic() < begin + max(timeout, absent) + window:
            dead = not alive(pid)
            if dead or all(known(t, time.monotonic()) for t in topics):
                break
            types = dict(node.get_topic_names_and_types())
            for topic in topics:
                if topic in types and topic not in subscribed:
                    subscribed.add(topic)
                    node.create_subscription(get_message(types[topic][0]), topic,
                                             lambda _, t=topic: heard(t), qos_for(topic))
            rclpy.spin_once(node, timeout_sec=0.1)
        out = {t: 0.0 if dead or t not in first else round(counts[t] / window, 1) for t in topics}
        out['_dead'] = dead or not alive(pid)
        out['_pubs'] = {t: names(node, t) for t in topics}
        return out
    finally:
        node.destroy_node()
        rclpy.try_shutdown()


if __name__ == '__main__':
    if sys.argv[1] == 'pubs':
        print('astro-pubs ' + json.dumps(publishers(sys.argv[3:], float(sys.argv[2]))), flush=True)
        sys.exit(0)
    timeout, window, pid, absent = float(sys.argv[1]), float(sys.argv[2]), int(sys.argv[3]), float(sys.argv[4])
    print('astro-rates ' + json.dumps(rates(sys.argv[5:], timeout, window, pid, absent)), flush=True)
