"""Read the camera (astro_zed5) for 10 s from astro_dev, as the boat's software does: rates and ages of the pictures,
the buoy detector's messages and the camera_info relay, whether the picture is live, and one picture in /tmp/camera.jpg."""
import sys, time
import cv2, numpy as np, rclpy
from rclpy.qos import qos_profile_sensor_data
from sensor_msgs.msg import CameraInfo, CompressedImage, Imu
from zed_msgs.msg import ObjectsStamped

ZED, SECONDS = '/front/zed_node', 10
TOPICS = {   # name: type, topic, the rate below which it fails (half the normal one)
    'pictures': (CompressedImage, f'{ZED}/rgb/color/rect/image/compressed', 7.5),
    'objects': (ObjectsStamped, f'{ZED}/obj_det/objects', 7.5),
    'camera_info': (CameraInfo, '/front_camera/camera_info', 7.5),
    'imu': (Imu, f'{ZED}/imu/data', 50)}
rclpy.init(); node = rclpy.create_node('check_camera')
got = {name: [] for name in TOPICS}   # (age, message)


def take(name):
    def add(message):
        now = node.get_clock().now().nanoseconds * 1e-9
        got[name].append((now - message.header.stamp.sec - message.header.stamp.nanosec * 1e-9, message))
    return add


def spin(seconds, done=lambda: False):
    end = time.monotonic() + seconds
    while time.monotonic() < end and not done():
        rclpy.spin_once(node, timeout_sec=0.2)


for name, (kind, topic, _) in TOPICS.items():
    node.create_subscription(kind, topic, take(name), qos_profile_sensor_data)
spin(60, lambda: all(got.values()))
for found in got.values():
    found.clear()
spin(SECONDS)
bad = []
for name, (_, _, least) in TOPICS.items():
    rate, ages = len(got[name]) / SECONDS, [age for age, _ in got[name]]
    print(f'{name}: {rate:.1f}/s' + (f', age {np.median(ages) * 1000:.0f} ms, worst {max(ages) * 1000:.0f}' if ages else ''))
    if rate < least:
        bad.append(f'{name} under {least:g}/s')
seen = [o for _, message in got['objects'] for o in message.objects]
print('detections:', ', '.join(sorted({f'{o.label} {o.confidence:.0f}%' for o in seen})) or 'none (no buoy in view, or too dark)')
if len(got['pictures']) > 1:
    first, last = (cv2.imdecode(np.frombuffer(bytes(m.data), np.uint8), cv2.IMREAD_COLOR)
                   for m in (got['pictures'][0][1], got['pictures'][-1][1]))
    change = cv2.absdiff(first, last).mean()
    size = np.median([len(m.data) for _, m in got['pictures']]) / 1000
    print(f'picture {last.shape[1]}x{last.shape[0]}, {size:.0f} kB, brightness {last.mean():.0f} of 255 '
          f'(spread {cv2.cvtColor(last, cv2.COLOR_BGR2GRAY).std():.0f}), change in {SECONDS} s {change:.1f}')
    if change < 0.2:   # a live sensor is noisy even in the dark
        bad.append('the picture is frozen or blank')
    if last.mean() < 6:
        bad.append('the picture is black (a dark room reads 10-20)')
    elif last.mean() < 40:
        print('dark: camera-bright.jpg is stretched to be seen')
    low, high = np.percentile(last, (1, 99.7))
    bright = np.clip((last.astype(np.float32) - low) / max(high - low, 1), 0, 1) ** 0.6 * 255
    cv2.imwrite('/tmp/camera.jpg', last)
    cv2.imwrite('/tmp/camera-bright.jpg', cv2.medianBlur(np.uint8(bright), 5))
sys.exit('camera: FAIL, ' + '; '.join(bad) if bad else 0)
