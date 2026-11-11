"""Inspect a teleop bag: signal plots, sample wrist frames, full wrist video.

Run with system python + ROS (not conda):
    source /opt/ros/jazzy/setup.bash
    python3 tools/inspect_bag.py ~/vla_data/<recording> ~/vla_data/<recording>_view
"""
import json, sys, os
import numpy as np, cv2
import matplotlib; matplotlib.use('Agg')
import matplotlib.pyplot as plt
import rosbag2_py
from rclpy.serialization import deserialize_message
from rosidl_runtime_py.utilities import get_message

bag, out = sys.argv[1], sys.argv[2]
os.makedirs(out, exist_ok=True)
r = rosbag2_py.SequentialReader()
r.open(rosbag2_py.StorageOptions(uri=bag, storage_id='mcap'), rosbag2_py.ConverterOptions('cdr', 'cdr'))
types = {t.name: t.type for t in r.get_all_topics_and_types()}
want = ['/joint_states', '/teleop/ee_pose', '/teleop/cmd_gripper', '/teleop/engaged',
        '/episode/status', '/wrist_cam/image_raw/compressed', '/teleop/cmd_twist']
r.set_filter(rosbag2_py.StorageFilter(topics=want))
cls = {t: get_message(types[t]) for t in want if t in types}

js_t, js_q, js_names = [], [], None
ee_t, ee_p = [], []
gr_t, gr_v = [], []
en_t, en_v = [], []
tw_t, tw_v = [], []
ep = []
img_t, imgs = [], []
vw = None
while r.has_next():
    topic, data, t_ns = r.read_next()
    t = t_ns * 1e-9
    m = deserialize_message(data, cls[topic])
    if topic == '/joint_states':
        js_names = list(m.name); js_t.append(t); js_q.append(list(m.position))
    elif topic == '/teleop/ee_pose':
        p = m.pose.position; ee_t.append(t); ee_p.append([p.x, p.y, p.z])
    elif topic == '/teleop/cmd_gripper':
        gr_t.append(t); gr_v.append(m.data)
    elif topic == '/teleop/engaged':
        en_t.append(t); en_v.append(m.data)
    elif topic == '/teleop/cmd_twist':
        tw_t.append(t); tw_v.append(np.linalg.norm([m.twist.linear.x, m.twist.linear.y, m.twist.linear.z]))
    elif topic == '/episode/status':
        ep.append((t, json.loads(m.data)))
    else:
        frame = cv2.imdecode(np.frombuffer(bytes(m.data), np.uint8), cv2.IMREAD_COLOR)
        if vw is None:
            h, w = frame.shape[:2]
            vw = cv2.VideoWriter(os.path.join(out, 'wrist_full.mp4'), cv2.VideoWriter_fourcc(*'mp4v'), 30, (w, h))
        vw.write(frame); img_t.append(t)
        if len(img_t) % 30 == 1:
            imgs.append((t, frame))
vw.release()

t0 = min(js_t[0], img_t[0])
js_t = np.array(js_t) - t0; js_q = np.array(js_q)
ee_t = np.array(ee_t) - t0; ee_p = np.array(ee_p)
img_t = np.array(img_t) - t0

# episodes from status changes
segs, cur = [], None
for t, s in ep:
    if s['state'] == 'recording' and (cur is None or cur['ep'] != s['episode']):
        cur = {'ep': s['episode'], 'start': t - t0, 'instr': s['instruction']}
    elif s['state'] in ('success', 'fail') and cur and cur['ep'] == s['episode'] and 'end' not in cur:
        cur['end'], cur['result'] = t - t0, s['state']; segs.append(cur); cur = None
if cur and 'end' not in cur:
    cur['end'], cur['result'] = js_t[-1], 'unfinished'; segs.append(cur)

print(f'recording length: {js_t[-1]:.1f} s')
print(f'joint names: {js_names}')
print(f'camera frames: {len(img_t)} ({len(img_t)/(img_t[-1]-img_t[0]):.1f} fps)')
print(f'episodes found: {len(segs)}')
for s in segs:
    n = ((img_t >= s["start"]) & (img_t <= s["end"])).sum()
    print(f'  ep {s["ep"]}: {s["start"]:6.1f}-{s["end"]:6.1f} s ({s["end"]-s["start"]:.1f} s, {n} frames) '
          f'{s["result"]:>10} | "{s["instr"]}"')
en_t = np.array(en_t) - t0; en_v = np.array(en_v)
print(f'engaged (clutch on): {en_v.mean()*100:.0f}% of the time')

# --- plot
fig, ax = plt.subplots(5, 1, figsize=(13, 13), sharex=True)
for i in range(min(6, js_q.shape[1])):
    ax[0].plot(js_t, js_q[:, i], label=js_names[i])
ax[0].set_ylabel('joint pos [rad]'); ax[0].legend(ncol=7, fontsize=8)
if js_q.shape[1] > 6:
    ax[1].plot(js_t, js_q[:, 6:], label=js_names[6:]); ax[1].legend(fontsize=8)
ax[1].plot(np.array(gr_t) - t0, gr_v, 'k--', label='cmd_gripper (0..1)'); ax[1].legend(fontsize=8)
ax[1].set_ylabel('gripper')
for i, c in enumerate('xyz'):
    ax[2].plot(ee_t, ee_p[:, i], label=f'ee {c}')
ax[2].set_ylabel('EE pos [m]'); ax[2].legend(fontsize=8)
ax[3].plot(np.array(tw_t) - t0, tw_v); ax[3].set_ylabel('|cmd lin vel| [m/s]')
ax[4].fill_between(en_t, en_v.astype(float), step='post', alpha=.4, label='engaged')
ax[4].plot(img_t[1:], np.clip(np.diff(img_t) * 30, 0, 3), lw=.5, label='cam frame gap (1 = 33 ms)')
ax[4].set_ylabel('clutch / cam'); ax[4].legend(fontsize=8); ax[4].set_xlabel('time [s]')
for a in ax:
    for s in segs:
        a.axvspan(s['start'], s['end'], color='green' if s['result'] == 'success' else 'red', alpha=.08)
fig.suptitle(f'{os.path.basename(bag.rstrip("/"))}  (green = success episode, red = fail/unfinished)')
fig.tight_layout(); fig.savefig(os.path.join(out, 'signals.png'), dpi=90)

# --- frame grid
pick = imgs[::max(1, len(imgs) // 12)][:12]
tiles = []
for t, f in pick:
    f = cv2.resize(f, (320, 240)); cv2.putText(f, f'{t - t0:.1f}s', (8, 24), 0, .8, (0, 255, 0), 2); tiles.append(f)
while len(tiles) % 4: tiles.append(np.zeros_like(tiles[0]))
grid = np.vstack([np.hstack(tiles[i:i + 4]) for i in range(0, len(tiles), 4)])
cv2.imwrite(os.path.join(out, 'frames.jpg'), grid)
print('wrote:', ', '.join(sorted(os.listdir(out))))
