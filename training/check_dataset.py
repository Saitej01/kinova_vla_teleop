#!/usr/bin/env python3
"""Check a LeRobot peg-in-hole dataset before training.

    ~/miniconda3/envs/lerobot/bin/python training/check_dataset.py ~/vla_data/lerobot_datasets/peg_in_hole
    ... --sheet sheet.png      also save first / middle / last camera frame of every episode

Checks: episodes and lengths, task texts, NaN / inf, frame timing, quaternion norms,
gripper range, state / action ranges, video decoding (black or missing frames).
Prints OK / WARN / FAIL lines; exit code 1 if anything FAILs.
"""
import argparse
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

MIN_EPISODES = 50          # SmolVLA authors: 25 episodes were not enough, 50 worked
fails, warns = [], []


def ok(msg):
    print(f'  OK    {msg}')


def warn(msg):
    warns.append(msg)
    print(f'  WARN  {msg}')


def fail(msg):
    fails.append(msg)
    print(f'  FAIL  {msg}')


def stack(df, col):
    return np.stack(df[col].to_numpy()).astype(np.float64)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('dataset', help='dataset folder (contains meta/info.json)')
    ap.add_argument('--sheet', help='save a contact sheet of camera frames to this .png')
    ap.add_argument('--decode-every', type=int, default=100, help='decode every N-th frame for the video check')
    a = ap.parse_args()

    root = Path(a.dataset).expanduser().resolve()
    info = json.load(open(root / 'meta/info.json'))
    feats = info['features']
    fps = info['fps']
    names = lambda k: feats[k].get('names') or [f'{k}[{i}]' for i in range(feats[k]['shape'][0])]
    cams = [k for k, f in feats.items() if f['dtype'] == 'video']

    print(f'== {root}')
    print(f'   fps {fps}, robot {info.get("robot_type")}, cameras {cams}')

    # ---------------------------------------------------------------- episodes / tasks
    print('\n[episodes]')
    df = pd.concat([pd.read_parquet(p) for p in sorted(root.glob('data/*/*.parquet'))], ignore_index=True)
    tasks = pd.read_parquet(root / 'meta/tasks.parquet')
    n_ep = df['episode_index'].nunique()
    lens = df.groupby('episode_index').size()
    (ok if n_ep >= MIN_EPISODES else warn)(f'{n_ep} episodes (recommended >= {MIN_EPISODES})')
    ok(f'{len(df)} frames = {len(df) / fps / 60:.1f} min; episode length {lens.min() / fps:.1f}'
       f'-{lens.max() / fps:.1f} s (mean {lens.mean() / fps:.1f} s)')
    short = lens[lens < 2 * fps]
    if len(short):
        warn(f'episodes shorter than 2 s: {list(short.index)}')
    for task, row in tasks.iterrows():
        cnt = df.loc[df['task_index'] == row['task_index'], 'episode_index'].nunique()
        ok(f'task {row["task_index"]}: "{task}" ({cnt} episodes)')

    # ---------------------------------------------------------------- numbers
    print('\n[values]')
    num_cols = [c for c, f in feats.items() if f['dtype'] in ('float32', 'float64') and c in df]
    bad = {c: int((~np.isfinite(stack(df, c))).sum()) for c in num_cols if np.ndim(df[c].iloc[0]) > 0}
    bad = {c: n for c, n in bad.items() if n}
    fail(f'NaN/inf values: {bad}') if bad else ok('no NaN / inf')

    dt = df.groupby('episode_index')['timestamp'].diff().dropna()
    if np.allclose(dt, 1 / fps, atol=1e-4):
        ok(f'timestamps evenly spaced (1/{fps} s)')
    else:
        fail(f'uneven timestamps: min {dt.min():.4f} max {dt.max():.4f} s')

    st, act = stack(df, 'observation.state'), stack(df, 'action')
    sn, an = names('observation.state'), names('action')
    for label, arr, nm in [('state', st, sn), ('action', act, an)]:
        qi = [nm.index(n) for n in nm if n.endswith(('qx', 'qy', 'qz', 'qw'))]
        if len(qi) == 4:
            qn = np.linalg.norm(arr[:, qi], axis=1)
            (ok if np.allclose(qn, 1, atol=1e-3) else fail)(
                f'{label} quaternion norm {qn.min():.4f}-{qn.max():.4f}')
            flips = (np.einsum('ij,ij->i', arr[1:, qi], arr[:-1, qi]) < 0)
            same_ep = (df['episode_index'].to_numpy()[1:] == df['episode_index'].to_numpy()[:-1])
            n_flip = int((flips & same_ep).sum())
            (ok if n_flip == 0 else warn)(f'{label} quaternion sign flips inside episodes: {n_flip}')

    g = act[:, an.index('gripper_cmd_rad')] if 'gripper_cmd_rad' in an else act[:, -1]
    ok(f'gripper command {g.min():.3f}-{g.max():.3f} rad') if g.max() - g.min() > 0.1 else \
        warn(f'gripper command barely changes ({g.min():.3f}-{g.max():.3f}): grasp not recorded?')

    still = (np.abs(np.diff(st[:, :6], axis=0)).max(axis=1) < 1e-5)
    pct = 100 * still.mean()
    (ok if pct < 20 else warn)(f'frames where the arm does not move: {pct:.1f}%')

    print('\n  ranges (min / max):')
    for label, arr, nm in [('observation.state', st, sn), ('action', act, an)]:
        print(f'  {label}')
        for i, n in enumerate(nm):
            print(f'    {n:18s} {arr[:, i].min():9.4f} {arr[:, i].max():9.4f}')

    # ---------------------------------------------------------------- videos
    print('\n[videos]')
    try:
        from lerobot.datasets.lerobot_dataset import LeRobotDataset
        ds = LeRobotDataset(f'local/{root.name}', root=root)
    except Exception as e:  # noqa: BLE001
        fail(f'LeRobotDataset could not open the dataset: {e}')
        ds = None
    sheet_rows = []
    if ds is not None:
        idx = sorted(set(range(0, len(ds), a.decode_every)) | {len(ds) - 1})
        dark = {c: 0 for c in cams}
        try:
            for i in idx:
                item = ds[i]
                for c in cams:
                    if float(item[c].mean()) < 0.04:          # images are float 0..1
                        dark[c] += 1
            ok(f'decoded {len(idx)} frames x {len(cams)} cameras')
            for c in cams:
                (ok if dark[c] == 0 else warn)(f'{c}: {dark[c]} near-black frames of {len(idx)}')
        except Exception as e:  # noqa: BLE001
            fail(f'video decoding failed at frame {i}: {e}')

        if a.sheet:
            from PIL import Image
            starts = df.groupby('episode_index')['index'].agg(['min', 'max'])
            for ep, (i0, i1) in starts.iterrows():
                row = []
                for i in (i0, (i0 + i1) // 2, i1):
                    item = ds[int(i)]
                    for c in cams:
                        img = (item[c].permute(1, 2, 0).numpy() * 255).clip(0, 255).astype(np.uint8)
                        row.append(Image.fromarray(img).resize((213, 160)))
                sheet_rows.append(row)
            W = 213 * len(sheet_rows[0])
            sheet = Image.new('RGB', (W, 160 * len(sheet_rows)))
            for r, row in enumerate(sheet_rows):
                for c, im in enumerate(row):
                    sheet.paste(im, (213 * c, 160 * r))
            sheet.save(a.sheet)
            ok(f'contact sheet ({len(sheet_rows)} episodes; per episode: start / middle / end, '
               f'cameras {[c.split(".")[-1] for c in cams]}) -> {a.sheet}')

    print(f'\n== {len(fails)} FAIL, {len(warns)} WARN')
    sys.exit(1 if fails else 0)


if __name__ == '__main__':
    main()
