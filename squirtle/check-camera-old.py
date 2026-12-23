"""Read the ZED and the buoy detector for 10 s: rates, a picture (/tmp/camera.jpg) and depth (/tmp/depth.png)."""
import sys, time
import numpy as np, cv2, rclpy
from rclpy.qos import QoSProfile, ReliabilityPolicy
from sensor_msgs.msg import Image, Imu, CompressedImage
from zed_interfaces.msg import ObjectsStamped
rclpy.init(); node = rclpy.create_node('check_camera'); got = {}
Z = '/front/zed_node'; best = QoSProfile(depth=5, reliability=ReliabilityPolicy.BEST_EFFORT)
def take(key):
    def f(m): got.setdefault(key, []).append(m); got[key][:-1] = [None] * (len(got[key]) - 1)
    return f
for key, kind, topic in (('rgb', Image, Z + '/rgb/image_rect_color'), ('depth', Image, Z + '/depth/depth_registered'),
                         ('boxes', ObjectsStamped, Z + '/obj_det/custom_boxes'), ('objects', ObjectsStamped, Z + '/obj_det/objects'), ('imu', Imu, Z + '/imu/data')):
    node.create_subscription(kind, topic, take(key), best)
end = time.monotonic() + 60
while not ('rgb' in got and 'boxes' in got) and time.monotonic() < end: rclpy.spin_once(node, timeout_sec=0.2)
got.clear(); start = time.monotonic()
while time.monotonic() - start < 10: rclpy.spin_once(node, timeout_sec=0.2)
rate = {k: len(got.get(k, [])) / 10 for k in ('rgb', 'depth', 'boxes', 'objects', 'imu')}
print('camera:', ', '.join(f'{k} {v:.1f}/s' for k, v in rate.items()))
if 'rgb' in got:
    m = got['rgb'][-1]; img = np.frombuffer(bytes(m.data), np.uint8).reshape(m.height, m.step)[:, :m.width * 4].reshape(m.height, m.width, 4)[:, :, :3]
    print(f'picture {m.width}x{m.height} {m.encoding}, brightness mean {img.mean():.0f} spread {img.std():.0f}'); cv2.imwrite('/tmp/camera.jpg', img)
    if img.mean() < 40: print('dark: camera-bright.jpg is stretched to be seen')
    lo, hi = np.percentile(img, (1, 99.7)); cv2.imwrite('/tmp/camera-bright.jpg', cv2.medianBlur(np.uint8(np.clip((img.astype(np.float32) - lo) / max(hi - lo, 1), 0, 1) ** 0.6 * 255), 5))
if 'depth' in got:
    m = got['depth'][-1]; d = np.frombuffer(bytes(m.data), '<f4').reshape(m.height, m.width); ok = np.isfinite(d)
    if ok.any(): print(f'depth: {ok.mean() * 100:.0f}% of pixels, median {np.median(d[ok]):.2f} m, range {d[ok].min():.2f}-{d[ok].max():.2f} m')
    cv2.imwrite('/tmp/depth.png', cv2.applyColorMap(np.uint8(np.where(ok, 255 - np.clip(d / 10, 0, 1) * 255, 0)), cv2.COLORMAP_JET))
if 'imu' in got:
    a = got['imu'][-1].linear_acceleration; print(f'imu: |a| {np.linalg.norm([a.x, a.y, a.z]):.2f} m/s2')
if rate['rgb'] < 1.5 or rate['boxes'] < 1.5: sys.exit('camera: FAIL, picture or detector missing or under 1.5/s')
