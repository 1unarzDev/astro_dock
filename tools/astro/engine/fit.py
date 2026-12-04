"""The pure maths of the tests: step metrics and Nav2 caps (open-loop characterization is hydroid's).

Planar vehicle, three body axes in a fixed order (two linear, one rotational); their names come from the
tests file. A velocity row is (t, vx, vy, wz, yaw) with yaw None when the odometry has none.
"""
import math

import numpy


# ---- step metrics ------------------------------------------------------------------------------

RISE_LOW, RISE_HIGH = 0.1, 0.9
SETTLING_BAND, SETTLING_FLOOR, TAIL_FRACTION = 0.05, 0.02, 0.2


def step_metrics(samples, target, start, end):
    """(time, value) samples of a step to ``target`` at ``start``: rise, overshoot, settling, SSE, IAE
    (archived analysis/step_response.py)."""
    window = [(t - start, v) for t, v in samples if start <= t <= end and v is not None]
    result = dict(target=target, samples=len(window), verdict='INCONCLUSIVE')
    if len(window) < 5 or target == 0:
        return result
    times = numpy.array([t for t, _ in window])
    sign, reference = numpy.sign(target), abs(target)
    values = sign * numpy.array([v for _, v in window])

    def crossing(level):
        above = numpy.nonzero(values >= level)[0]
        return float(times[above[0]]) if above.size else None
    low, high = crossing(RISE_LOW * reference), crossing(RISE_HIGH * reference)
    tolerance = max(SETTLING_BAND * reference, SETTLING_FLOOR)
    outside = numpy.nonzero(numpy.abs(values - reference) > tolerance)[0]
    if not outside.size:
        settling = 0.0
    elif outside[-1] + 1 < len(times):
        settling = float(times[outside[-1] + 1])
    else:
        settling = None
    tail = values[int(len(values) * (1 - TAIL_FRACTION)):]
    error = numpy.abs(reference - values)
    result.update(
        rise_time=high - low if low is not None and high is not None else None,
        overshoot=max(0.0, float(values.max() - reference) / reference),
        settling_time=settling,
        steady_state_error=float(reference - tail.mean()),
        iae=float(numpy.sum((error[1:] + error[:-1]) / 2 * numpy.diff(times))),
        verdict='SETTLED' if settling is not None else 'NOT SETTLED')
    return result


# ---- Nav2 caps (archived analysis/characterization.py rule_limits) --------------------------------

def rule_limits(rules, tau, rotational):
    """The limits the boat's lag allows, per axis: (velocity, acceleration). With lag T = tau + delay and
    ramps of k lags (a = v / (k T)), stopping takes v^2 / 2a + v T = v T (k / 2 + 1), which must fit in
    the stop distance D: v = D / (T (k / 2 + 1)). A turn overshoots by about wz T, kept to half the yaw
    tolerance: wz = tol / (2 T). ``tau`` maps axis -> s; ``rotational`` names the rotational axis."""
    k, delay = float(rules['ramp_lags']), float(rules['delay_s'])
    lag = {axis: float(value) + delay for axis, value in tau.items()}
    velocity = {axis: (float(rules['yaw_tolerance']) / (2 * lag[axis]) if axis == rotational
                       else float(rules['stop_distance_m']) / (lag[axis] * (k / 2 + 1))) for axis in lag}
    return velocity, {axis: velocity[axis] / (k * lag[axis]) for axis in lag}


def step_slope(metrics):
    """The 10-90 % slope (unit/s) of one step's metrics (step_metrics: target, rise_time), or None."""
    rise, target = metrics.get('rise_time'), metrics.get('target')
    if not rise or not target:
        return None
    return (RISE_HIGH - RISE_LOW) * abs(float(target)) / float(rise)


def nav2_limits(velocity, acceleration, t95s, rules, axes, rotational, deceleration=None, slopes=None,
                holds=None):
    """{velocity: [..], acceleration: [..]} in axis order: what the boat showed, capped by its lag, and
    ``why``: per axis, which rule set each limit (measured, or the stop-distance / yaw-tolerance /
    ramp cap with its lag).

    With ``rules.accel_margin`` the acceleration is that fraction of what the boat showed: the smallest of the
    closed-loop step slope (``slopes``: axis -> (10-90 % slope of its largest steps, the slower sign; their
    amplitude)), the
    open-loop acceleration and, when measured, the deceleration (Nav2 takes one value for both). Without it,
    the ramp cap v / (ramp_lags lag) still bounds the acceleration.

    With ``rules.velocity_margin`` and a held rate (``holds``: axis -> the largest step a closed-loop run held
    settled, both signs, and its slower 10-90 % rise) the velocity is that fraction of it, within the open-loop
    velocity and the lag caps (stop distance, yaw tolerance) with the closed-loop lag of that step; an axis
    without one keeps the lag caps with the open-loop t95."""
    tau = {axis: float(t95s[axis]) / 3.0 for axis in axes}
    cap_v, cap_a = rule_limits(rules, tau, rotational)
    lag = {axis: tau[axis] + float(rules['delay_s']) for axis in axes}
    margin, v_margin = rules.get('accel_margin'), rules.get('velocity_margin')
    why, accel, speed = {}, {}, {}
    for a in axes:
        rule = (f'yaw_tolerance {float(rules["yaw_tolerance"]):g} / (2 lag)' if a == rotational else
                f'stop_distance_m {float(rules["stop_distance_m"]):g} / (lag (ramp_lags/2 + 1))')
        if v_margin is not None and (holds or {}).get(a):
            held, rise = (float(x) for x in holds[a])
            closed = rise / math.log(9.0) + float(rules['delay_s'])   # first order: 10-90 % rise = tau ln 9
            shown = {f'velocity_margin {float(v_margin):g} x held {held:.3g}': float(v_margin) * held,
                     'measured': float(velocity[a]),
                     f'{rule}, closed-loop lag {closed:.2f}s': rule_limits(rules, {a: closed - float(rules['delay_s'])},
                                                                         rotational)[0][a]}
            v = min(shown, key=shown.get)
            speed[a] = shown[v]
        else:
            speed[a] = min(float(velocity[a]), cap_v[a])
            v = ('measured' if float(velocity[a]) <= cap_v[a] else f'{rule}, lag {lag[a]:.2f}s')
        if margin is not None:
            shown = {'acceleration': float(acceleration[a])}
            if (slopes or {}).get(a):
                slope, size = slopes[a]
                shown[f'step slope at {float(size):.3g}'] = float(slope)
            if (deceleration or {}).get(a):
                shown['deceleration'] = float(deceleration[a])
            source = min(shown, key=shown.get)
            accel[a] = float(margin) * shown[source]
            acc = f'accel_margin {float(margin):g} x {source} {shown[source]:.3g}'
        else:
            accel[a] = min(float(acceleration[a]), cap_a[a])
            acc = ('measured' if float(acceleration[a]) <= cap_a[a] else f'v / (ramp_lags lag), lag {lag[a]:.2f}s')
        why[a] = dict(velocity=v, acceleration=acc)
    return dict(velocity=[round(speed[a], 4) for a in axes],
                acceleration=[round(accel[a], 4) for a in axes]), why
