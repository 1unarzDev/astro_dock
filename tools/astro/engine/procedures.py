"""The test types a tests file composes: steps (closed loop) and nav2 (no motion). Each runs alone, writes one result
file (its changes, the upstream keys it ran on, a one-line summary), logs `test start/done/abort` and prints
its layer, old -> new and the exact `astro apply` command. Nothing here names a robot: topics, axes, keys,
spaces and parameters all come from the tests file.

Open-loop characterization (decoupling, speed curves, motion limits, t95, drift) is not measured here: a
characterization tool such as hydroid measures it and writes an astro result (`hydroid export astro`), which
`astro apply` puts into the state like any other; steps and nav2 then read those keys."""

import yaml

from . import apply as applying
from . import log, results     # fit (numpy) is imported by the test types that run

TYPES = ('steps', 'nav2')
DEFAULT_LAYER = {'steps': 'velocity loop', 'nav2': 'nav2 limits'}


class Abort(Exception):
    pass


class Spec:
    """A tests file: topics, axes, spaces, tests, groups, and optionally `defaults:` (a file whose keys
    stand in for keys the state file does not set), `rotational:` (the rotational axis) and `gates:` (latched
    JSON states that may stop the boat: [{state, held, cause, clear}], dotted paths; a test refuses to start
    while a `held` field is set, naming its cause and how to clear it)."""

    def __init__(self, path, find=None):
        self.path = path
        data = yaml.safe_load(open(path)) or {}
        self.topics = data.get('topics') or {}
        self.axes = list(data.get('axes') or [])
        self.rotational = data.get('rotational') or (self.axes[-1] if self.axes else None)
        self.spaces = data.get('spaces') or {}
        self.tests = data.get('tests') or {}
        self.groups = data.get('groups') or {}
        self.defaults_path = data.get('defaults')
        self.lane = data.get('lane') or {}        # {state, field, want, cause, fix}: who drives during a hold
        self.nodes = list(data.get('nodes') or [])          # the nodes astro status names
        self.gates = list(data.get('gates') or ([data['gate']] if data.get('gate') else []))
        self._find = find
        for name, test in self.tests.items():
            if test.get('type') not in TYPES:
                raise ValueError(f'{path}: tests.{name}.type must be one of {", ".join(TYPES)}')
            if test.get('axis') is not None and test['axis'] not in self.axes:
                raise ValueError(f'{path}: tests.{name}.axis {test["axis"]!r} is not one of axes {self.axes}')

    def defaults(self):
        if not self.defaults_path:
            return {}
        path = self._find(self.defaults_path) if self._find else self.defaults_path
        return yaml.safe_load(open(path)) or {}

    def expand(self, name, seen=()):
        if name in self.tests:
            return [name]
        if name in self.groups:
            if name in seen:
                raise ValueError(f'group cycle at {name}')
            return [t for item in self.groups[name] for t in self.expand(item, (*seen, name))]
        raise KeyError(name)

    def order(self):
        """Every test in ladder order: the `all` group, else the file's order."""
        out = []
        for test in (self.expand('all') if 'all' in self.groups else []) + list(self.tests):
            if test not in out:
                out.append(test)
        return out

    def layer(self, name):
        test = self.tests[name]
        return test.get('layer') or DEFAULT_LAYER[test['type']]

    def space(self, name):
        if name not in self.spaces:
            raise ValueError(f'no space {name!r} (spaces: {", ".join(self.spaces)})')
        return self.spaces[name]


def fmt(value):
    if isinstance(value, float):
        return f'{value + 0.0:.4g}'
    if isinstance(value, list):
        return '[' + ', '.join(fmt(v) for v in value) + ']'
    if isinstance(value, dict):
        return '{' + ', '.join(f'{k}: {fmt(v)}' for k, v in value.items()) + '}'
    return str(value)


class Context:
    """What a run needs: the spec, the state file, the data root, the events topic, a runner factory."""

    def __init__(self, spec, state_path, data_root, events=None, sim_time=False, make_runner=None, out=print):
        self.spec, self.state_path, self.data_root = spec, state_path, data_root
        self.events, self.sim_time, self.out = events, sim_time, out
        self.make_runner = make_runner
        self.progress = 'start'
        self.software = {}            # repo -> commit, recorded in each result
        self.holds = []               # raw samples of each hold, recorded in each result
        self.before_start = None      # called once the node is ready, before the test starts (astro test: rec)

    def state(self):
        return applying.load_state(self.state_path)     # Broken when empty or cut off: never run on it

    def log(self, kind, message, echo=True):
        return log.write(self.data_root, kind, message, self.events, echo=echo)


# ---- one test --------------------------------------------------------------------------------------

def run(ctx, name, space='large', amp=None):
    spec, test = ctx.spec, ctx.spec.tests[name]
    kind = test['type']
    defaults = spec.defaults()
    state = ctx.state()
    room = spec.space(space) if kind == 'steps' else {}
    amplitude = float(amp if amp is not None else room.get('amp', 0.5)) if room else None
    upstream = results.snapshot(state, defaults, test.get('upstream'))
    base = dict(test=name, type=kind, layer=spec.layer(name), space=space if room else None,
                amp=amplitude, state=results.state_hash(ctx.state_path), upstream=upstream,
                software=ctx.software)
    ctx.holds = []
    ctx.out(f'{name}: {spec.layer(name)} ({kind})')
    if kind == 'nav2':
        outcome = nav2(ctx, test, state, defaults)
        return finish(ctx, name, test, base, outcome, state, defaults)
    topics = spec.topics
    command_topic = topics.get('velocity')
    if not command_topic or not topics.get('odom'):
        raise Abort(f'{spec.path}: topics needs velocity and odom')
    runner = ctx.make_runner(command_topic, topics['odom'], topics.get('battery'), ctx.sim_time)
    if spec.gates and hasattr(runner, 'follow_gates'):
        runner.follow_gates(spec.gates)     # the gates' discovery runs while the test gets ready
    try:
        if not runner.wait_ready():
            raise Abort(f'no odometry on {topics["odom"]} (or no /clock with sim time)')
        if getattr(ctx, 'before_start', None):  # e.g. the bag's recorder subscribed, so the start line is in it
            try:
                ctx.before_start()
            except Exception as error:
                raise Abort(str(error)) from None
        batt = f' batt={runner.battery:.1f}V' if runner.battery else ''
        amp_text = f' space={space} amp={amplitude:g}' if room else ''
        ctx.log('test', f'start {name} {amp_text} state={base["state"]}{batt}')
        states = (runner.gate_states(spec.gates) if hasattr(runner, 'gate_states')     # all at once
                  else [runner.gate_state(gate) for gate in spec.gates])
        for gate, (seen, held) in zip(spec.gates, states):
            if held:
                raise Abort(f'{gate.get("name", gate["state"])}: {fmt(held)} ({gate["state"]}); '
                            f'{gate.get("clear", "clear it")}, then run again')
            if not seen:
                ctx.out(f'  warning: no state on {gate["state"]} (is the stack up?)')
        if spec.lane.get('state') and hasattr(runner, 'watch'):
            runner.watch(spec.lane)
        outcome = steps(ctx, runner, test, state, defaults, room, amplitude)
    except KeyboardInterrupt:
        runner.close()
        ctx.log('test', f'abort {name} at {ctx.progress} (ctrl-c)')
        results.save(log.day_dir(ctx.data_root), dict(base, status='aborted', reason='ctrl-c', at=ctx.progress,
                                                      holds=ctx.holds))
        raise
    except (Abort, ValueError) as error:
        runner.close()
        ctx.log('test', f'abort {name} at {ctx.progress} ({error})')
        results.save(log.day_dir(ctx.data_root), dict(base, status='aborted', reason=str(error), at=ctx.progress,
                                                      holds=ctx.holds))
        raise Abort(str(error)) from None
    runner.close()
    return finish(ctx, name, test, base, outcome, state, defaults)


def finish(ctx, name, test, base, outcome, state, defaults):
    result = dict(base, status='done', **outcome)
    if (test.get('apply') or {}).get('restart'):
        result['restart'] = test['apply']['restart']
    if ctx.holds:
        result['holds'] = ctx.holds
    path = results.save(log.day_dir(ctx.data_root), result)
    tail = f' -> astro apply {name}' if result.get('changes') else ''
    ctx.log('test', f'done  {name}  {result["summary"]}{tail}')
    if result.get('changes'):
        _, diffs = applying.changed(state, defaults, result['changes'], ctx.spec.axes)
        for key, old, new in diffs:
            if old != new:
                ctx.out(f'  {key}  {fmt(old)} -> {fmt(new)}')
        ctx.out(f'  apply: astro apply {name}    (result {path})')
    else:
        ctx.out(f'  result {path} (nothing to apply)')
    return path


def neutral(n):
    return [0.0] * n


LANE_MAX_OFF_S = 0.5


def off_lane(log, t0, t1, want):
    """Seconds of [t0, t1] the lane log ((t, value, cause), in time order) shows a value other than
    ``want``, and the last such (value, cause). Before the first message the value is unknown (not counted)."""
    off, last, bad = 0.0, None, None
    for i, (t, value, cause) in enumerate(log):
        end = log[i + 1][0] if i + 1 < len(log) else t1
        low, high = max(t, t0), min(end, t1)
        if high > low and value != want:
            off += high - low
            bad = (value, cause)
        last = t
    return off, bad


def check_lane(ctx, runner, t0, t1):
    lane = ctx.spec.lane
    log = getattr(runner, 'lane_log', None)
    if not lane.get('state') or log is None:
        return
    off, bad = off_lane(log, t0, t1, lane.get('want', 'auto'))
    if off > LANE_MAX_OFF_S:
        raise Abort(f'{lane["state"]} input is {bad[0]} ({bad[1]}) for {off:.1f} s of the measure window, '
                    f'not {lane.get("want", "auto")}: {lane.get("fix", "give the lane back")}')


HOLD_HZ = 30.0       # result samples are decimated to about this rate
CLOCKS_APART_S = 1.0  # t_sensor is left out when the message stamps are this far from the node clock


def record(ctx, main, command, start, end, rows, baseline=None, measure=None):
    """One hold for the result file: its command (axis, sign, level; the efforts sent), start (command on) and
    end on the node clock, the neutral baseline [b0, b1] and measure window [m0, end] before and in it, and
    body-frame odometry from the baseline's start to end (t on the node clock; t_sensor, the message stamps,
    only when they are on the same clock), decimated to about HOLD_HZ."""
    kept, last = [], None
    for r in rows:
        if last is None or r[0] - last >= 1.0 / HOLD_HZ - 1e-6:
            kept.append(r)
            last = r[0]

    def column(k):
        return [None if len(r) <= k or r[k] is None else round(float(r[k]), 4) for r in kept]
    axis, sign, level = main or (None, None, None)
    samples = dict(t=column(0), vx=column(1), vy=column(2), wz=column(3), yaw=column(4))
    offsets = sorted(abs(r[0] - r[7]) for r in kept if len(r) >= 8 and r[7] is not None)
    if offsets and offsets[len(offsets) // 2] <= CLOCKS_APART_S:
        samples['t_sensor'] = [None if len(r) < 8 or r[7] is None else round(float(r[7]), 4) for r in kept]
    hold = dict(command=dict(axis=axis, sign=sign, level=level, efforts=[round(float(v) + 0.0, 4) for v in command]),
                start=round(start, 3), end=round(end, 3))
    if baseline:
        hold['baseline'] = [round(t, 3) for t in baseline]
    if measure:
        hold['measure'] = [round(t, 3) for t in measure]
    ctx.holds.append(dict(hold, samples=samples))


def steps(ctx, runner, test, state, defaults, room, amplitude):
    from . import fit
    axes = ctx.spec.axes
    j, n, axis = axes.index(test['axis']), len(axes), test['axis']
    limit_key = test.get('limits')
    limit = applying.get(state, f'{limit_key}.{axis}') if limit_key else None
    if limit_key and not limit:
        raise Abort(f'no {limit_key}.{axis} in the state: characterize the vehicle (e.g. hydroid run, then '
                    f'hydroid export astro) and astro apply the result first')
    target_v = float(test.get('fraction', 0.5)) * float(limit) * (amplitude / float(room.get('amp', amplitude))) \
        if limit else float(test.get('target', 0.3))
    baseline_s, step_s, coast_s = (float(test.get(k, d)) for k, d in
                                   (('baseline_s', 2), ('step_s', 6), ('coast_s', 3)))
    metrics, parts = {}, []
    for count, sign in enumerate((1, -1), 1):
        ctx.progress = f'step {count}/2'
        b0, b1 = runner.hold(neutral(n), baseline_s)
        command = neutral(n)
        command[j] = sign * target_v
        t_on, t_off = runner.hold(command, step_s)
        runner.hold(neutral(n), coast_s)
        record(ctx, (axis, sign, target_v), command, t_on, t_off, runner.window(b0, t_off), (b0, b1), (t_on, t_off))
        check_lane(ctx, runner, t_on, t_off)
        samples = [(r[0], r[1 + j]) for r in runner.window(t_on, t_off)]
        m = fit.step_metrics(samples, sign * target_v, t_on, t_off)
        name = f'{axis}{"+" if sign > 0 else "-"}'
        metrics[name] = {k: (round(v, 4) if isinstance(v, float) else v) for k, v in m.items()}
        unit = 'rad/s' if axis == ctx.spec.rotational else 'm/s'

        def sec(v):
            return 'none' if v is None else f'{v:.2f}s'
        over, sse = m.get('overshoot'), m.get('steady_state_error')
        parts.append(f'{name} to {target_v:.3g}{unit}: rise={sec(m.get("rise_time"))} '
                     f'over={"none" if over is None else f"{100 * over:.0f}%"} settle={sec(m.get("settling_time"))} '
                     f'sse={"none" if sse is None else f"{sse:.3f}{unit}"}')
    gains = test.get('gains')
    hint = f' (tune live: ros2 param set {gains})' if gains else ''
    return dict(summary=' | '.join(parts) + hint, measured=metrics)


def step_slopes(ctx, tests, axes):
    """axis -> (slope, amplitude): the 10-90 % slope of the largest steps any done run of its step test
    (``tests``: axis -> test name) recorded, the slower sign; axes without one are left out (the open-loop
    acceleration then rules)."""
    from . import fit
    out = {}
    for axis in axes:
        best = None
        for result in results.load_all(ctx.data_root):
            if result.get('test') != tests.get(axis) or result.get('status') != 'done':
                continue
            steps = [m for m in (result.get('measured') or {}).values() if isinstance(m, dict)]
            slopes = [fit.step_slope(m) for m in steps]
            if not steps or None in slopes:
                continue
            size = max(abs(float(m['target'])) for m in steps)
            if best is None or size >= best[0]:
                best = (size, min(slopes))
        if best:
            out[axis] = (best[1], best[0])
    return out


def step_holds(ctx, tests, axes):
    """axis -> (held, rise): the largest step (|target|) a done run of its step test (``tests``: axis -> test
    name) held settled in every sign, and that run's slower 10-90 % rise; axes without one are left out (the
    lag caps with the open-loop t95 then rule)."""
    out = {}
    for axis in axes:
        for result in results.load_all(ctx.data_root):
            if result.get('test') != tests.get(axis) or result.get('status') != 'done':
                continue
            steps = [m for m in (result.get('measured') or {}).values() if isinstance(m, dict)]
            if steps and all(m.get('verdict') == 'SETTLED' and m.get('target') and m.get('rise_time')
                             for m in steps):
                held = min(abs(float(m['target'])) for m in steps)
                if held >= out.get(axis, (0.0, 0.0))[0]:
                    out[axis] = (held, max(float(m['rise_time']) for m in steps))
    return out


def nav2(ctx, test, state, defaults):
    from . import fit
    axes, source, target = ctx.spec.axes, test.get('from') or {}, test.get('apply') or {}
    values = {}
    for part in ('velocity', 'acceleration', 't95'):
        key = source.get(part)
        values[part] = applying.get(state, key) if key else None
        missing = [a for a in axes if not isinstance(values[part], dict) or values[part].get(a) is None]
        if missing:
            raise Abort(f'no {key}.{"/".join(missing)} in the state: characterize the vehicle (e.g. hydroid run, '
                        f'then hydroid export astro) and astro apply the result first')
    decel_key = source.get('deceleration')
    deceleration = applying.get(state, decel_key) if decel_key else None
    limits, why = fit.nav2_limits(values['velocity'], values['acceleration'], values['t95'], test['rules'],
                                  axes, ctx.spec.rotational, deceleration if isinstance(deceleration, dict) else None,
                                  step_slopes(ctx, source.get('steps') or {}, axes),
                                  step_holds(ctx, source.get('steps') or {}, axes))
    for k, a in enumerate(axes):
        unit = 'rad/s' if a == ctx.spec.rotational else 'm/s'
        ctx.out(f'  {a}: velocity {limits["velocity"][k]:g} {unit} ({why[a]["velocity"]}), '
                f'acceleration {limits["acceleration"][k]:g} {unit}/s ({why[a]["acceleration"]})')
    summary = f'velocity={fmt(limits["velocity"])} acceleration={fmt(limits["acceleration"])}'
    return dict(summary=summary, changes=[dict(key=target.get('key'), value=limits)],
                measured=dict(why=why), live=list(target.get('live') or []))

