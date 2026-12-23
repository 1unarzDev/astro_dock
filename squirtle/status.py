"""What squirtle's sensors send now, in about 10 s: boat-sensors status. Run in astro_dev: python3 - [old] (no camera then).
Exit 1 when the lidar's clouds or the camera's pictures are missing or slow, the picture is bad, nobody checks it, or stills fail."""
import json
import sys
import time

FIND_S = 6.0                          # who has not been heard by then is missing (ROS may need over 3 s to find all)
WINDOW_S, SLOW, FAST = 1.5, 0.5, 1.5  # listen this long; what is outside this share of the normal rate is said
RATES = {'lidar': 10.0, 'camera': 15.0}


def lines(rate, health, stills, camera=True):
    """(what to print, whether all is well) of the messages a second, camera_health's report and image_capture's."""
    def stream(name, what):
        share = rate[name] / RATES[name]
        if rate[name] < 1:
            return f'{name}: NO {what.upper()}'
        return (f'{name}: {rate[name]:.1f} {what}/s' + (' SLOW' if share < SLOW else '')
                + (f' TOO MANY (normal {RATES[name]:.0f}): two programs send them, stop and start' if share > FAST else ''))
    good = all(max(1, SLOW * RATES[name]) <= rate[name] <= FAST * RATES[name] for name in (('lidar', 'camera') if camera else ('lidar',)))
    out = [stream('lidar', 'clouds')]
    if not camera:
        return out, good
    text = stream('camera', 'pictures')
    if health is None:
        good, text = False, text + '; NOBODY CHECKS WHAT IS IN THEM: camera_health is not running'
    elif health['alarm']:
        good, text = False, text + f'; ALARM: {health["title"]}, {health["detail"]}'
    else:
        text += f'; the picture is {health["state"]}' + (f', brightness {health["mean"]:.0f} of 255' if 'mean' in health else '')
    out.append(text)
    if stills is None:
        good = False
        out.append('stills: image_capture is NOT RUNNING, none can be saved')
    elif stills['active']:
        failed = stills['session'].get('errors', 0)
        good = good and not failed
        out.append(f'stills: on, {stills["session"]["saved"]} saved in this run (tag {stills["tag"]})'
                   + (f'; {failed} FAILED: is the disk full?' if failed else ''))
    else:
        out.append('stills: off' + (f'; {stills["note"]}' if stills.get('note') else ''))
    return out, good


def heard(seen, camera=True):
    """Has everybody been heard who can be? No use waiting for the pictures that camera_health misses too."""
    missing = [name for name, messages in seen.items() if not messages and (camera or name == 'lidar')]
    return not missing or missing == ['camera'] and seen['health'][-1]['alarm']


def listen(seen, camera, spin, clock=time.monotonic):
    """Find everybody, then count the clouds and the pictures afresh for WINDOW_S."""
    end = clock() + FIND_S
    while clock() < end and not heard(seen, camera):
        spin()
    seen['lidar'], seen['camera'] = [], []
    end = clock() + WINDOW_S
    while clock() < end:
        spin()


def main():
    import rclpy
    from rclpy.qos import DurabilityPolicy, QoSProfile, qos_profile_sensor_data
    from sensor_msgs.msg import CompressedImage, PointCloud2
    from std_msgs.msg import String
    rclpy.init()
    node = rclpy.create_node('boat_sensors_status')
    seen = {'lidar': [], 'camera': [], 'health': [], 'stills': []}
    # The pictures themselves: their camera_info goes on, at up to 30/s, while nobody asks for a picture.
    for name, kind, topic in (('lidar', PointCloud2, '/points'),
                              ('camera', CompressedImage, '/front/zed_node/rgb/color/rect/image/compressed')):
        node.create_subscription(kind, topic, lambda _, n=name: seen[n].append(time.monotonic()), qos_profile_sensor_data)
    latched = QoSProfile(depth=1, durability=DurabilityPolicy.TRANSIENT_LOCAL)
    for name, topic in (('health', '/front_camera/health'), ('stills', '/images/status')):
        node.create_subscription(String, topic, lambda m, n=name: seen[n].append(json.loads(m.data)), latched)
    camera = 'old' not in sys.argv[1:]
    listen(seen, camera, lambda: rclpy.spin_once(node, timeout_sec=0.1))
    rate = {name: len(seen[name]) / WINDOW_S for name in RATES}
    out, good = lines(rate, (seen['health'] or [None])[-1], (seen['stills'] or [None])[-1], camera)
    print('\n'.join(out))
    return 0 if good else 1


if __name__ == '__main__':
    sys.exit(main())
