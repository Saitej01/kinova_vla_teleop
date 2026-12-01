#!/usr/bin/env python3
"""Quick check of a recorded session: were episodes marked, was the clutch engaged, did the robot move?

Run in the lerobot conda env (needs rosbags):
    python tools/check_session.py ~/vla_data/session_YYYYMMDD_HHMMSS
Reads only small topics, so it is fast even for a 10 GB bag.
"""
import json
import sys
from pathlib import Path

import numpy as np
from rosbags.highlevel import AnyReader

TOPICS = {'/episode/status', '/teleop/engaged', '/joint_states'}


def main():
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    path = Path(sys.argv[1])
    if path.is_file():
        path = path.parent                      # accept the .mcap or metadata.yaml too
    with AnyReader([path]) as r:
        t0 = r.start_time
        dur = (r.end_time - t0) / 1e9
        conns = [c for c in r.connections if c.topic in TOPICS]
        last_ep, eps = None, []
        prev_eng, eng_start, eng_segs = False, None, []
        q = []
        for c, t, raw in r.messages(connections=conns):
            m = r.deserialize(raw, c.msgtype)
            s = (t - t0) / 1e9
            if c.topic == '/episode/status':
                d = json.loads(m.data)
                key = (d['episode'], d['state'])
                if key != last_ep:
                    eps.append((s, d['episode'], d['state'], d['instruction']))
                    last_ep = key
            elif c.topic == '/teleop/engaged':
                if m.data and not prev_eng:
                    eng_start = s
                if prev_eng and not m.data:
                    eng_segs.append((eng_start, s))
                prev_eng = m.data
            else:
                q.append(list(m.position[:6]))
        if prev_eng:
            eng_segs.append((eng_start, dur))

    print(f'{path}\nduration {dur / 60:.1f} min\n')
    # label corrections (same file the converter uses): <session>/episode_labels.json, e.g. {"11": "fail"}
    fixes_file = path / 'episode_labels.json'
    fixes = {int(k): v for k, v in json.loads(fixes_file.read_text()).items()} if fixes_file.exists() else {}
    for i, (s, ep, st, ins) in enumerate(eps):
        if st in ('success', 'fail', 'discard') and ep in fixes and fixes[ep] != st:
            eps[i] = (s, ep, fixes[ep], ins + f'   (recorded "{st}", corrected in episode_labels.json)')

    print('Episode state changes (episode_manager):')
    for s, ep, st, ins in eps:
        print(f'  {s:8.1f}s  episode {ep:3d}  {st:9s} "{ins}"')
    n_ok = sum(1 for e in eps if e[2] == 'success')
    n_fail = sum(1 for e in eps if e[2] == 'fail')
    n_disc = sum(1 for e in eps if e[2] == 'discard')
    print(f'  -> {n_ok} success, {n_fail} fail, {n_disc} discarded\n')

    total = sum(b - a for a, b in eng_segs)
    print(f'Clutch engaged: {len(eng_segs)} times, {total:.0f} s in total')
    if q:
        Q = np.degrees(np.unwrap(np.array(q), axis=0))
        print(f'Joint travel (sum over all joints): {np.abs(np.diff(Q, axis=0)).sum():.0f} deg')

    problems = []
    if n_ok == 0:
        problems.append('no success episode (e) - nothing to convert (was s pressed in the episode_manager '
                        'terminal?)')
    if not eng_segs:
        problems.append('clutch never engaged - no teleoperation in this recording')
    print('\nRESULT: ' + ('OK, convertible' if not problems else 'NOT USABLE\n  - ' + '\n  - '.join(problems)))


if __name__ == '__main__':
    main()
