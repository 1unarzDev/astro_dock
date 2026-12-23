"""What squirtle's sensors send now, in about 4 s: boat-sensors status. Run in astro_dev: python3 - [old] (no camera then).
Exit 1 when the lidar or the camera's pictures are missing, the picture is bad, or nobody checks it."""
import json
import sys
import time

WINDOW_S, SLOW = 2.5, 0.5            # listen this long; under SLOW of the normal rate is said
RATES = {'lidar': 10.0, 'camera': 15.0}


def lines(rate, health, stills, camera=True):
    """(what to print, whether all is well) of the messages a second, camera_health's report and image_capture's."""
    out, good = [], rate['lidar'] >= 1
    slow = {name: ' SLOW' if value < SLOW * RATES[name] else '' for name, value in rate.items()}
    out.append(f'lidar: {rate["lidar"]:.1f} clouds/s{slow["lidar"]}' if good else 'lidar: NO CLOUDS')
    if not camera:
        return out, good
    good = good and rate['camera'] >= 1
    text = f'camera: {rate["camera"]:.1f} pictures/s{slow["camera"]}' if rate['camera'] >= 1 else 'camera: NO PICTURES'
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
        out.append(f'stills: on, {stills["session"]["saved"]} saved in this run (tag {stills["tag"]})')
    else:
        out.append('stills: off' + (f'; {stills["note"]}' if stills.get('note') else ''))
    return out, good


def main():
    import rclpy
    from rclpy.qos import DurabilityPolicy, QoSProfile, qos_profile_sensor_data
    from sensor_msgs.msg import CameraInfo, PointCloud2
    from std_msgs.msg import String
    rclpy.init()
    node = rclpy.create_node('boat_sensors_status')
    seen = {'lidar': [], 'camera': [], 'health': [], 'stills': []}
    for name, kind, topic in (('lidar', PointCloud2, '/points'),
                              ('camera', CameraInfo, '/front/zed_node/rgb/color/rect/camera_info')):
        node.create_subscription(kind, topic, lambda _, n=name: seen[n].append(time.monotonic()), qos_profile_sensor_data)
    latched = QoSProfile(depth=1, durability=DurabilityPolicy.TRANSIENT_LOCAL)
    for name, topic in (('health', '/front_camera/health'), ('stills', '/images/status')):
        node.create_subscription(String, topic, lambda m, n=name: seen[n].append(json.loads(m.data)), latched)
    camera = 'old' not in sys.argv[1:]
    begin = start = time.monotonic()
    while time.monotonic() - start < WINDOW_S:
        rclpy.spin_once(node, timeout_sec=0.1)
        now = time.monotonic()
        # The window opens when everybody has been heard, or after 2 s: a silent one is missing.
        if start == begin and (all(seen.values()) or now - begin > 2.0):
            start = now
            seen['lidar'], seen['camera'] = [], []
    rate = {name: len(seen[name]) / WINDOW_S for name in RATES}
    out, good = lines(rate, (seen['health'] or [None])[-1], (seen['stills'] or [None])[-1], camera)
    print('\n'.join(out))
    return 0 if good else 1


if __name__ == '__main__':
    sys.exit(main())
