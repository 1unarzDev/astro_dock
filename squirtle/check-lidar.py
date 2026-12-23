"""Read /points for 10 s: rate, points per scan, ranges, and a top view in /tmp/cloud.png."""
import sys, time
import numpy as np, cv2, rclpy
from rclpy.qos import qos_profile_sensor_data
from sensor_msgs.msg import PointCloud2
from diagnostic_msgs.msg import DiagnosticArray
rclpy.init(); node = rclpy.create_node('check_lidar'); clouds, ages, host = [], [], {}
def cloud(m):
    now = node.get_clock().now().nanoseconds * 1e-9
    clouds.append(m); ages.append(now - m.header.stamp.sec - m.header.stamp.nanosec * 1e-9)
def diag(m):
    for s in m.status:
        if s.hardware_id.startswith('host:'): host.update({v.key: v.value for v in s.values})
node.create_subscription(PointCloud2, '/points', cloud, qos_profile_sensor_data)
node.create_subscription(DiagnosticArray, '/diagnostics', diag, 10)
end = time.monotonic() + 25
while not clouds and time.monotonic() < end: rclpy.spin_once(node, timeout_sec=0.2)
clouds.clear(); ages.clear(); start = time.monotonic()
while time.monotonic() - start < 10: rclpy.spin_once(node, timeout_sec=0.2)
if not clouds: sys.exit('lidar: FAIL, no /points')
m = clouds[-1]; off = {f.name: f.offset for f in m.fields}
raw = np.frombuffer(bytes(m.data), np.uint8).reshape(-1, m.point_step)
xyz = np.stack([raw[:, off[k]:off[k] + 4].copy().view('<f4')[:, 0] for k in 'xyz'], 1); xyz = xyz[np.isfinite(xyz).all(1)]
r = np.linalg.norm(xyz, axis=1); rate = len(clouds) / 10
print(f'lidar: {rate:.1f} clouds/s on /points, frame {m.header.frame_id}, {len(xyz)} points in the last, '
      f'range {r.min():.1f}-{r.max():.1f} m (median {np.median(r):.1f}), age {np.median(ages) * 1000:.0f} ms')
print('host:', host)
span = max(5.0, float(np.percentile(r, 95))); img = np.zeros((800, 800, 3), np.uint8)
for ring in range(1, int(span) + 1, max(1, int(span / 5))): cv2.circle(img, (400, 400), int(ring / span * 380), (60, 60, 60), 1); cv2.putText(img, f'{ring} m', (404, 396 - int(ring / span * 380)), 0, .45, (150, 150, 150), 1)
for x, y, z in xyz:
    u, v = int(400 - y / span * 380), int(400 - x / span * 380)
    if 0 <= u < 799 and 0 <= v < 799: img[v:v + 2, u:u + 2] = cv2.applyColorMap(np.uint8([[np.clip((z + 1.5) / 3 * 255, 0, 255)]]), cv2.COLORMAP_JET)[0, 0]
cv2.imwrite('/tmp/cloud.png', img); sys.exit(0 if rate >= 5 else 'lidar: FAIL, under 5 clouds/s')
