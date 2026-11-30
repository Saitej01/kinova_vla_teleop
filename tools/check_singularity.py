#!/usr/bin/env python3
"""Is the Gen3 Lite at / near a singularity or a joint limit?  (Cartesian/twist control stops there)

Run in the lerobot conda env (needs pinocchio):
  # joint angles in degrees as shown in the Kinova web app (0..360 or -180..180)
  python tools/check_singularity.py 358.8 0.2 120.4 320.5 307.9 37.2
  # or scan a recorded session and list where the arm got close to a singularity / limit
  python tools/check_singularity.py --bag ~/vla_data/session_YYYYMMDD_HHMMSS

Singular poses of the Gen3 Lite (from its URDF):
  wrist    joint 5 ~ 0 deg          (joints 4 and 6 in line: the tool cannot rotate one way)
  elbow    joint 3 ~ -8 deg         (arm stretched straight: cannot move further out)
  shoulder wrist above the base axis (joint 1 cannot help: no sideways motion)
"""
import argparse
import math
from pathlib import Path

import numpy as np
import pinocchio as pin

URDF = Path.home() / ('kinova_vla_teleop/install/kortex_description/share/kortex_description/'
                      'robots/gen3_lite.urdf')
FRAME = 'tool_frame'
SING, NEAR = 0.02, 0.05       # smallest singular value of the 6x6 Jacobian (home pose ~0.11)
LIMIT_MARGIN = 10.0           # deg: warn when a joint is this close to its limit


class Arm:
    def __init__(self):
        self.m = pin.buildModelFromUrdf(str(URDF))
        self.d = self.m.createData()
        self.fid = self.m.getFrameId(FRAME)
        self.lo = np.degrees(self.m.lowerPositionLimit[:6])
        self.hi = np.degrees(self.m.upperPositionLimit[:6])

    def analyse(self, q_deg):
        q_deg = (np.asarray(q_deg, float) + 180.0) % 360.0 - 180.0
        q = np.zeros(self.m.nq)
        q[:6] = np.radians(q_deg)
        J = pin.computeFrameJacobian(self.m, self.d, q, self.fid, pin.LOCAL_WORLD_ALIGNED)[:, :6]
        U, s, Vt = np.linalg.svd(J)
        smin = s[-1]
        # which joints make up the "lost" motion, and which tool direction is blocked
        v = np.abs(Vt[-1])
        u = U[:, -1]
        if v[3] + v[5] > 1.2 and abs(q_deg[4]) < 25:
            kind = 'WRIST (joint 5 near 0 deg)'
        elif v[1] + v[2] > 0.9 and v[0] < 0.4 and np.linalg.norm(u[:3]) > 0.5:
            kind = 'ELBOW (arm stretched straight)'
        else:
            kind = 'SHOULDER (wrist above the base axis)'
        if np.linalg.norm(u[:3]) >= np.linalg.norm(u[3:]):
            d = u[:3] / np.linalg.norm(u[:3])
            blocked = f'moving along base [x y z] = {np.round(d, 2)}'
        else:
            d = u[3:] / np.linalg.norm(u[3:])
            blocked = f'rotating about base [x y z] = {np.round(d, 2)}'
        margins = np.minimum(q_deg - self.lo, self.hi - q_deg)
        return q_deg, smin, kind, blocked, margins


def report(arm, q_in):
    q_deg, smin, kind, blocked, margins = arm.analyse(q_in)
    print('joints [deg, -180..180]:', np.round(q_deg, 1))
    print(f'singularity measure (smallest singular value): {smin:.4f}   '
          f'(home ~0.11, near < {NEAR}, singular < {SING})')
    if smin < NEAR:
        lvl = 'AT' if smin < SING else 'NEAR'
        print(f'  -> {lvl} {kind} singularity; hard/impossible: {blocked}')
    else:
        print('  -> not near a singularity')
    for j in range(6):
        if margins[j] < LIMIT_MARGIN:
            where = (f'is {margins[j]:.1f} deg from its limit' if margins[j] >= 0
                     else f'is AT its limit ({-margins[j]:.1f} deg past the URDF value)')
            print(f'  -> JOINT LIMIT: joint {j + 1} {where} ({arm.lo[j]:.1f}..{arm.hi[j]:.1f} deg)')
    if smin >= NEAR and margins.min() >= LIMIT_MARGIN:
        print('  -> no singularity / joint-limit reason found for this pose')


def scan_bag(arm, path):
    from rosbags.highlevel import AnyReader
    names = [f'joint_{i}' for i in range(1, 7)]
    with AnyReader([Path(path)]) as r:
        t0 = r.start_time
        conns = [c for c in r.connections if c.topic == '/joint_states']
        rows = []
        for c, t, raw in r.messages(connections=conns):
            m = r.deserialize(raw, c.msgtype)
            idx = {n: i for i, n in enumerate(m.name)}
            if all(n in idx for n in names):
                q = np.degrees([m.position[idx[n]] for n in names])
                _, smin, kind, _, margins = arm.analyse(q)
                bad = smin < NEAR or margins.min() < LIMIT_MARGIN
                why = (kind if smin < NEAR else f'joint {int(np.argmin(margins)) + 1} limit') if bad else ''
                rows.append(((t - t0) / 1e9, smin, why, q))
    # group consecutive bad samples into windows
    win = None
    print(f'{len(rows)} joint states, {rows[-1][0] / 60:.1f} min' if rows else 'no /joint_states')
    for ts, smin, why, q in rows + [(math.inf, 1.0, '', None)]:
        if why and win is None:
            win = [ts, ts, smin, why, q]
        elif why and win is not None and why == win[3]:
            win[1] = ts
            if smin < win[2]:
                win[2], win[4] = smin, q
        else:
            if win is not None:
                print(f'  {win[0]:8.1f}-{win[1]:8.1f}s  {win[3]:38s} min measure {win[2]:.4f}  '
                      f'joints {np.round(win[4], 0)}')
            win = [ts, ts, smin, why, q] if why else None


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('joints', nargs='*', type=float, help='6 joint angles in degrees')
    ap.add_argument('--bag', help='scan a recorded session folder instead')
    a = ap.parse_args()
    arm = Arm()
    if a.bag:
        scan_bag(arm, a.bag)
    elif len(a.joints) == 6:
        report(arm, a.joints)
    else:
        ap.error('give 6 joint angles or --bag')


if __name__ == '__main__':
    main()
