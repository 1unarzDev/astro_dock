"""The one ROS node of a test run: publishes a geometry_msgs/Twist command at 20 Hz on the node clock (so
use_sim_time follows /clock), records nav_msgs/Odometry body twist and yaw, and on Ctrl-C (or any error)
publishes zeros several times before it lets go."""
import math
import time

from ..probe import DISCOVER_S      # discovery's time, as the stack probes allow it

RATE_HZ = 20.0
GATE_S = 3.0           # a gate's latched state, once its publisher is known, comes within this
STALE_S = 0.5          # a hold stops when the newest odometry is older than this


class Runner:
    def __init__(self, command_topic, odom_topic, battery_topic=None, sim_time=False):
        import rclpy
        from rclpy.parameter import Parameter
        from rclpy.signals import SignalHandlerOptions
        from geometry_msgs.msg import Twist
        from nav_msgs.msg import Odometry
        self.rclpy, self.Twist = rclpy, Twist
        # Python's own SIGINT handler stays: Ctrl-C raises KeyboardInterrupt with the context still up,
        # so neutral can still be published.
        rclpy.init(signal_handler_options=SignalHandlerOptions.NO)
        self.began = time.monotonic()
        self.node = rclpy.create_node('astro_test', parameter_overrides=[
            Parameter('use_sim_time', Parameter.Type.BOOL, bool(sim_time))])
        # no command topic: passive (`watch`), nothing is ever published
        self.pub = self.node.create_publisher(Twist, command_topic, 10) if command_topic else None
        self.efforts = []                 # (t, x, y, wz) of the listened command (listen)
        self.rows = []                    # (t, vx, vy, wz, yaw, x, y, header stamp)
        self.battery = None
        self.node.create_subscription(Odometry, odom_topic, self._odom, 20)
        if battery_topic:
            from sensor_msgs.msg import BatteryState
            self.node.create_subscription(BatteryState, battery_topic, self._battery, 5)
        self.command = [0.0, 0.0, 0.0]

    def now(self):
        return self.node.get_clock().now().nanoseconds * 1e-9

    def _odom(self, msg):
        q = msg.pose.pose.orientation
        norm = q.w * q.w + q.x * q.x + q.y * q.y + q.z * q.z
        yaw = math.atan2(2 * (q.w * q.z + q.x * q.y), 1 - 2 * (q.y * q.y + q.z * q.z)) if norm > 0.5 else None
        t = msg.twist.twist
        stamp = msg.header.stamp.sec + msg.header.stamp.nanosec * 1e-9
        self.rows.append((self.now(), t.linear.x, t.linear.y, t.angular.z, yaw,
                          msg.pose.pose.position.x, msg.pose.pose.position.y, stamp))

    def _battery(self, msg):
        self.battery = msg.voltage

    def _send(self, command):
        if self.pub is None:
            return
        msg = self.Twist()
        msg.linear.x, msg.linear.y, msg.angular.z = (float(v) for v in command)
        self.pub.publish(msg)

    def gate_state(self, gate, timeout=GATE_S):
        """A latched JSON state (gate: {state, held, cause}; dotted paths): (seen, the cause or held value, or None)."""
        return self.gate_states([gate], timeout)[0]

    def follow_gates(self, gates):
        """Subscribe to the gates' latched states now (as the latching publisher has them: reliable, transient
        local), so their discovery runs while the test gets ready; gate_states reads them."""
        import json
        from rclpy.qos import DurabilityPolicy, QoSProfile, ReliabilityPolicy
        from std_msgs.msg import String
        qos = QoSProfile(depth=1, reliability=ReliabilityPolicy.RELIABLE, durability=DurabilityPolicy.TRANSIENT_LOCAL)
        self.gate_seen = getattr(self, 'gate_seen', {})
        self.gate_subs = getattr(self, 'gate_subs', {})

        def state(topic, msg):
            try:
                self.gate_seen[topic] = json.loads(msg.data)
            except ValueError:
                pass
        for topic in dict.fromkeys(g['state'] for g in gates):
            if topic not in self.gate_subs:
                self.gate_subs[topic] = (time.monotonic(), self.node.create_subscription(
                    String, topic, lambda m, t=topic: state(t, m), qos))

    def gate_states(self, gates, timeout=GATE_S):
        """gate_state of each of GATES, all read at once. A gate's state counts as missing only after TIMEOUT s
        from its subscription and, while no publisher of it is discovered yet, DISCOVER_S from the node's
        start (discovery alone can take seconds; the latched state comes as soon as the publisher is found)."""
        self.follow_gates(gates)
        topics = list(dict.fromkeys(g['state'] for g in gates))

        def waiting(topic, now):
            if topic in self.gate_seen:
                return False
            since = self.gate_subs[topic][0]
            if now < since + timeout:
                return True
            return not self.node.get_publishers_info_by_topic(topic) and now < self.began + DISCOVER_S
        while any(waiting(t, time.monotonic()) for t in topics):
            self.rclpy.spin_once(self.node, timeout_sec=0.05)
        end = time.monotonic() + 1.0          # a publisher just found: its latched state is on its way
        while any(t not in self.gate_seen and self.node.get_publishers_info_by_topic(t) for t in topics) \
                and time.monotonic() < end:
            self.rclpy.spin_once(self.node, timeout_sec=0.05)
        out = []
        for gate in gates:
            found = self.gate_seen.get(gate['state'])
            if not isinstance(found, dict):
                out.append((False, None))
                continue

            def get(path, node=found):
                for part in str(path).split('.'):
                    node = node.get(part) if isinstance(node, dict) else None
                return node
            held = get(gate.get('held', 'hold'))
            if held and gate.get('cause'):
                held = get(gate['cause']) or held
            out.append((True, held))
        return out

    def watch(self, lane):
        """Record the arbiter's latched JSON state during the run (lane: {state, field, cause}):
        self.lane_log gets (t, field value, cause value) on each message."""
        import json
        from rclpy.qos import DurabilityPolicy, QoSProfile, ReliabilityPolicy
        from std_msgs.msg import String
        qos = QoSProfile(depth=1, reliability=ReliabilityPolicy.RELIABLE, durability=DurabilityPolicy.TRANSIENT_LOCAL)
        self.lane_log = []

        def state(msg):
            try:
                data = json.loads(msg.data)
            except ValueError:
                return
            if isinstance(data, dict):
                self.lane_log.append((self.now(), data.get(lane.get('field', 'input')), data.get(lane.get('cause', 'cause'))))
        self.node.create_subscription(String, lane['state'], state, qos)

    def listen(self, topic):
        """Record a Twist command someone else sends (the mux output): self.efforts gets (t, x, y, wz)."""
        def effort(msg):
            self.efforts.append((self.now(), msg.linear.x, msg.linear.y, msg.angular.z))
        self.node.create_subscription(self.Twist, topic, effort, 20)

    def listen_single(self, topic):
        """Record the one-thruster test command (std_msgs/Float32MultiArray [index, effort]): self.singles
        gets (t, index, effort)."""
        from std_msgs.msg import Float32MultiArray
        self.singles = []

        def single(msg):
            if len(msg.data) == 2:
                self.singles.append((self.now(), int(msg.data[0]), float(msg.data[1])))
        self.node.create_subscription(Float32MultiArray, topic, single, 20)

    def listen_gps(self, topic):
        """Record the GPS fix type (mavros_msgs/GPSRAW, MAVLink GPS_RAW_INT: 4 DGPS, 5 RTK float, 6 RTK fixed):
        self.gps gets (t, fix_type). Without mavros_msgs nothing is recorded."""
        self.gps = []
        try:
            from mavros_msgs.msg import GPSRAW
        except ImportError:
            return
        self.node.create_subscription(GPSRAW, topic, lambda msg: self.gps.append((self.now(), int(msg.fix_type))), 5)

    def get_params(self, node, names, timeout=3.0):
        """{name: list of floats or None} from ``node`` (GetParameters); {} when it does not answer."""
        from rcl_interfaces.srv import GetParameters
        client = self.node.create_client(GetParameters, f'{node.rstrip("/")}/get_parameters')
        try:
            if not client.wait_for_service(timeout_sec=timeout):
                return {}
            future = client.call_async(GetParameters.Request(names=list(names)))
            end = time.monotonic() + timeout
            while not future.done() and time.monotonic() < end:
                self.rclpy.spin_once(self.node, timeout_sec=0.05)
            if not future.done():
                return {}
            return {name: (list(value.double_array_value) or None) for name, value in zip(names, future.result().values)}
        finally:
            self.node.destroy_client(client)

    def set_params(self, node, values, timeout=3.0):
        """Set {name: list of floats} on ``node`` in one SetParameters request; raises when refused."""
        from rcl_interfaces.srv import SetParameters
        from rclpy.parameter import Parameter
        clients = self.__dict__.setdefault('_param_clients', {})
        if node not in clients:
            clients[node] = self.node.create_client(SetParameters, f'{node.rstrip("/")}/set_parameters')
        client = clients[node]
        if not client.wait_for_service(timeout_sec=timeout):
            raise RuntimeError(f'{node} has no set_parameters service (is the driver up?)')
        request = SetParameters.Request(parameters=[
            Parameter(name, Parameter.Type.DOUBLE_ARRAY, [float(v) for v in value]).to_parameter_msg()
            for name, value in values.items()])
        future = client.call_async(request)
        end = time.monotonic() + timeout
        while not future.done() and time.monotonic() < end:
            self.rclpy.spin_once(self.node, timeout_sec=0.05)
        if not future.done():
            raise RuntimeError(f'{node} did not answer set_parameters')
        refused = [r.reason for r in future.result().results if not r.successful]
        if refused:
            raise RuntimeError(f'{node} refused {", ".join(values)}: {"; ".join(refused)}')

    def wait_ready(self, timeout=10.0):
        """Until the clock runs and odometry arrives; False after ``timeout`` wall seconds."""
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            self.rclpy.spin_once(self.node, timeout_sec=0.05)
            if self.now() > 0 and self.rows:
                return True
        return False

    def hold(self, command, seconds):
        """Publish ``command`` for ``seconds`` of node time (passive: just listen); returns (t0, t1)."""
        self.command = list(command) if command is not None else [0.0, 0.0, 0.0]
        t0 = self.now()
        next_send, period = t0, 1.0 / RATE_HZ
        while True:
            now = self.now()
            if now - t0 >= seconds:
                return t0, now
            if now - t0 > STALE_S and (not self.rows or now - self.rows[-1][0] > STALE_S):
                self.neutral()
                raise ValueError(f'odometry stopped (newest sample {now - self.rows[-1][0] if self.rows else now - t0:.1f} s old)')
            if now >= next_send:
                self._send(self.command)
                next_send = max(next_send + period, now)
            self.rclpy.spin_once(self.node, timeout_sec=period / 4)

    def window(self, t0, t1):
        return [r for r in self.rows if t0 <= r[0] <= t1]

    def neutral(self, repeats=5):
        self.command = [0.0, 0.0, 0.0]
        for _ in range(repeats):
            self._send(self.command)
            time.sleep(0.02)

    def close(self):
        try:
            self.neutral()
        finally:
            self.node.destroy_node()
            self.rclpy.try_shutdown()
