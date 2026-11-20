#!/usr/bin/env python3
"""Offline evaluation of a trained policy on recorded episodes (no robot needed).

For sampled frames of each episode the policy sees the recorded cameras + state + task and
predicts an action chunk (50 future actions). The chunk is compared with the actions the
operator really commanded over the next 50 frames.

    ~/miniconda3/envs/lerobot/bin/python training/eval_offline.py ~/vla_data/runs/peg_v1
    ... --checkpoint 010000          a specific checkpoint instead of 'last'
    ... --episodes 45 46 47          which episodes (default: the held-out ones, else all)
    ... --stride 5                   predict every 5th frame (default)

Output (in <run>/eval_offline/<checkpoint>/):
    summary.txt      errors at horizon 1 / 10 / 25 / 50 steps, model vs 'stand still' baseline
    samples.csv      one row per prediction and horizon step
    episode_XXX.png  real vs predicted x / y / z / gripper over the episode

How to read it: the model is only useful if its error is clearly BELOW the 'stand still'
baseline (= predicting that the robot stays where it is). Open-loop errors grow with the horizon;
on the robot the chunk is re-predicted every few steps, so horizon 1-10 matters most.
"""
import argparse
import json
from pathlib import Path

import numpy as np
import pandas as pd
import torch

HORIZONS = [1, 10, 25, 50]


def quat_err_deg(q1, q2):
    q1 = q1 / np.linalg.norm(q1, axis=-1, keepdims=True)
    q2 = q2 / np.linalg.norm(q2, axis=-1, keepdims=True)
    d = np.abs(np.sum(q1 * q2, axis=-1)).clip(0, 1)
    return np.degrees(2 * np.arccos(d))


def errors(pred, gt):
    """pred, gt: (H, 8) = x y z qx qy qz qw gripper -> (H, 3): pos mm, rot deg, gripper rad."""
    return np.stack([np.linalg.norm(pred[:, :3] - gt[:, :3], axis=1) * 1000,
                     quat_err_deg(pred[:, 3:7], gt[:, 3:7]),
                     np.abs(pred[:, 7] - gt[:, 7])], axis=1)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('run', help='run folder (~/vla_data/runs/<name>) or a pretrained_model folder')
    ap.add_argument('--checkpoint', default='last', help="checkpoint name in <run>/checkpoints (default 'last')")
    ap.add_argument('--dataset', help='dataset folder (default: the one the run was trained on)')
    ap.add_argument('--episodes', type=int, nargs='+', help='episodes to evaluate (default: held-out, else all)')
    ap.add_argument('--stride', type=int, default=5, help='predict every N-th frame')
    ap.add_argument('--out', help='output folder')
    a = ap.parse_args()

    run = Path(a.run).expanduser().resolve()
    ckpt = run if (run / 'config.json').exists() else run / 'checkpoints' / a.checkpoint / 'pretrained_model'
    tcfg = json.load(open(ckpt / 'train_config.json'))
    rename_map = tcfg.get('rename_map') or {}
    root = Path(a.dataset or tcfg['dataset']['root']).expanduser().resolve()
    ck_name = ckpt.parent.resolve().name if ckpt.name == 'pretrained_model' else 'model'
    out = Path(a.out) if a.out else (run / 'eval_offline' / ck_name if ckpt != run else run / 'eval_offline')
    out.mkdir(parents=True, exist_ok=True)

    from lerobot.configs.policies import PreTrainedConfig
    from lerobot.datasets.lerobot_dataset import LeRobotDataset
    from lerobot.policies.factory import get_policy_class, make_pre_post_processors
    from lerobot.processor.rename_processor import rename_batch_keys

    print(f'checkpoint {ckpt}\ndataset    {root}')
    cfg = PreTrainedConfig.from_pretrained(ckpt)
    policy = get_policy_class(cfg.type).from_pretrained(ckpt)
    policy.to(cfg.device).eval()
    pre, post = make_pre_post_processors(policy.config, pretrained_path=ckpt)

    ds = LeRobotDataset(f'local/{root.name}', root=root)
    df = ds.hf_dataset.with_format(None).to_pandas()
    ep_rng = df.groupby('episode_index')['index'].agg(['min', 'max'])
    all_eps = list(ep_rng.index)
    if a.episodes:
        eps = a.episodes
    else:
        split = tcfg['dataset'].get('eval_split', 0.0) or 0.0
        n_eval = int(np.ceil(len(all_eps) * split))
        eps = all_eps[-n_eval:] if n_eval else all_eps
        print(f'episodes   {"held-out (eval_split " + str(split) + ")" if n_eval else "all (no held-out split)"}: {eps}')
    actions = np.stack(df['action'].to_numpy()).astype(np.float64)
    state = np.stack(df['observation.state'].to_numpy()).astype(np.float64)
    torch.manual_seed(0)

    rows = []
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    for ep in eps:
        i0, i1 = int(ep_rng.loc[ep, 'min']), int(ep_rng.loc[ep, 'max'])
        policy.reset()
        preds = {}
        for i in range(i0, i1 + 1, a.stride):
            item = ds[i]
            batch = {k: v.unsqueeze(0) for k, v in item.items()
                     if k.startswith('observation.') and torch.is_tensor(v)}
            batch['task'] = [item['task']]
            batch = pre(rename_batch_keys(batch, rename_map))
            with torch.no_grad():
                chunk = policy.predict_action_chunk(batch)
            chunk = post(chunk)
            chunk = (chunk[0] if chunk.ndim == 3 else chunk).float().cpu().numpy().astype(np.float64)
            H = min(len(chunk), i1 + 1 - i)
            gt = actions[i:i + H]
            stay = np.concatenate([np.repeat(state[i:i + 1, 7:14], H, 0), gt[:1, 7:8].repeat(H, 0)], 1)
            em, eb = errors(chunk[:H], gt), errors(stay, gt)
            preds[i] = chunk
            for h in range(H):
                rows.append({'episode': ep, 'frame': i - i0, 'h': h + 1,
                             'pos_mm': em[h, 0], 'rot_deg': em[h, 1], 'grip_rad': em[h, 2],
                             'base_pos_mm': eb[h, 0], 'base_rot_deg': eb[h, 1]})
        # ------------------------------------------------ plot
        t = np.arange(i1 - i0 + 1) / ds.fps
        fig, ax = plt.subplots(4, 1, figsize=(12, 9), sharex=True)
        labels = ['x [mm]', 'y [mm]', 'z [mm]', 'gripper [rad]']
        cols = [0, 1, 2, 7]
        for k, (c, lab) in enumerate(zip(cols, labels)):
            s = 1000 if c < 3 else 1
            ax[k].plot(t, actions[i0:i1 + 1, c] * s, 'k', lw=1.5, label='real action')
            for n, (i, ch) in enumerate(sorted(preds.items())):
                H = min(len(ch), i1 + 1 - i)
                tt = (i - i0 + np.arange(H)) / ds.fps
                if n % 4 == 0:   # every 4th chunk as a thin line, all first steps as dots
                    ax[k].plot(tt, ch[:H, c] * s, color='tab:orange', lw=0.7, alpha=0.6)
                ax[k].plot(tt[0], ch[0, c] * s, '.', color='tab:red', ms=3)
            ax[k].set_ylabel(lab)
            ax[k].grid(alpha=0.3)
        ax[0].plot([], [], color='tab:orange', label='predicted chunk')
        ax[0].plot([], [], '.', color='tab:red', label='predicted next action')
        ax[0].legend(loc='upper right', fontsize=8)
        ax[-1].set_xlabel('time in episode [s]')
        fig.suptitle(f'episode {ep}  ({ck_name})')
        fig.tight_layout()
        fig.savefig(out / f'episode_{ep:03d}.png', dpi=90)
        plt.close(fig)
        print(f'  episode {ep}: {len(preds)} predictions')

    r = pd.DataFrame(rows)
    r.to_csv(out / 'samples.csv', index=False)
    lines = [f'checkpoint {ckpt}', f'dataset {root}', f'episodes {eps}, stride {a.stride}', '',
             f'{"horizon":>8} | {"pos err mm":>10} {"rot err deg":>11} {"grip err":>8} | '
             f'{"stand-still: pos mm":>19} {"rot deg":>7}']
    for h in HORIZONS:
        s = r[r['h'] == h]
        if len(s):
            lines.append(f'{h:>4} ({h / ds.fps:4.2f}s) | {s.pos_mm.mean():10.1f} {s.rot_deg.mean():11.2f} '
                         f'{s.grip_rad.mean():8.3f} | {s.base_pos_mm.mean():19.1f} {s.base_rot_deg.mean():7.2f}')
    lines.append(f'{"all":>8} | {r.pos_mm.mean():10.1f} {r.rot_deg.mean():11.2f} {r.grip_rad.mean():8.3f} | '
                 f'{r.base_pos_mm.mean():19.1f} {r.base_rot_deg.mean():7.2f}')
    txt = '\n'.join(lines)
    (out / 'summary.txt').write_text(txt + '\n')
    print('\n' + txt + f'\n\nresults -> {out}')


if __name__ == '__main__':
    main()
