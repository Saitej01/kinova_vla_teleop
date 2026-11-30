#!/usr/bin/env python3
"""Plot training metrics from the log written by train_smolvla.sh (works while training runs).

    ~/miniconda3/envs/lerobot/bin/python training/plot_metrics.py peg_v1
    ~/miniconda3/envs/lerobot/bin/python training/plot_metrics.py ~/vla_data/runs/peg_v1.log

Reads the lerobot-train lines  "step:200 smpl:3K ep:3 epch:0.07 loss:0.180 grdn:2.1 lr:1.0e-04 ...",
prints the latest values and writes <log>.png (loss, gradient norm, learning rate).
"""
import re
import sys
from pathlib import Path

import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt  # noqa: E402

RUNS_DIR = Path.home() / 'vla_data' / 'runs'
LINE = re.compile(r'step:(\S+) .*?epch:(\S+) loss:(\S+) grdn:(\S+) lr:(\S+) .*?step_s:(\S+)')


def num(s):
    """lerobot prints big numbers as 2K / 1M."""
    m = {'K': 1e3, 'M': 1e6, 'B': 1e9}
    return float(s[:-1]) * m[s[-1]] if s[-1] in m else float(s)


def main():
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    arg = Path(sys.argv[1]).expanduser()
    log = arg if arg.suffix == '.log' else RUNS_DIR / f'{arg.name}.log'
    if not log.exists():
        raise SystemExit(f'no log: {log}')
    rows = [tuple(num(x) for x in m.groups()) for m in LINE.finditer(log.read_text(errors='ignore'))]
    if not rows:
        raise SystemExit(f'no "step: ... loss: ..." lines yet in {log}')
    step, epoch, loss, grdn, lr, step_s = map(list, zip(*rows))

    print(f'{log.name}: {len(rows)} log points, last step {step[-1]:.0f} (epoch {epoch[-1]:.2f})')
    print(f'  loss {loss[0]:.3f} (first) -> {min(loss):.3f} (best) -> {loss[-1]:.3f} (last)')
    print(f'  grad norm {grdn[-1]:.2f}   lr {lr[-1]:.1e}   {step_s[-1]:.2f} s/step')

    fig, ax = plt.subplots(3, 1, figsize=(9, 9), sharex=True)
    ax[0].plot(step, loss, lw=0.8)
    ax[0].set_yscale('log')
    ax[0].set_ylabel('loss (log scale)')
    ax[1].plot(step, grdn, lw=0.8, color='tab:orange')
    ax[1].set_ylabel('gradient norm')
    ax[2].plot(step, lr, lw=0.8, color='tab:green')
    ax[2].set_ylabel('learning rate')
    ax[2].set_xlabel('step')
    for a in ax:
        a.grid(alpha=0.3)
    fig.suptitle(f'{log.stem}: step {step[-1]:.0f}, loss {loss[-1]:.3f}')
    fig.tight_layout()
    out = log.with_suffix('.png')
    fig.savefig(out, dpi=110)
    print(f'  plot -> {out}')


if __name__ == '__main__':
    main()
