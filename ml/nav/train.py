"""Reinforcement learning (PPO) of obstacle avoidance in simulated rooms (ml/nav/env.py).

    ~/lms-ml/bin/python -m ml.nav.train          (WSL; minutes on the laptop GPU)

Writes rover/nav_policy.npz: plain matrices, so the Pi needs only numpy. Whether the rover uses it is decided by
ml.nav.compare, not here.
"""

import argparse
import time
from pathlib import Path

import numpy as np
import torch
from torch import nn

from ml.nav.env import DT, Rooms
from rover.planner import MAX_V, MAX_W, OBS

OUT = Path(__file__).resolve().parents[2] / "rover" / "nav_policy.npz"


def net(out: int) -> nn.Sequential:
    layers = [nn.Linear(OBS, 128), nn.Tanh(), nn.Linear(128, 128), nn.Tanh(), nn.Linear(128, out)]
    for m in layers[::2]:
        nn.init.orthogonal_(m.weight, 1.0)
        nn.init.zeros_(m.bias)
    nn.init.orthogonal_(layers[-1].weight, 0.01)
    return nn.Sequential(*layers)


def command(a: torch.Tensor):
    a = a.clamp(-1, 1)
    return torch.where(a[:, 0] > 0, a[:, 0], a[:, 0] * 0.5) * MAX_V, a[:, 1] * MAX_W, a


def save(actor: nn.Sequential, path: str) -> None:
    mats = [m for m in actor if isinstance(m, nn.Linear)]
    np.savez(
        path,
        **{f"w{i}": m.weight.detach().cpu().numpy() for i, m in enumerate(mats)},
        **{f"b{i}": m.bias.detach().cpu().numpy() for i, m in enumerate(mats)},
    )


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--iters", type=int, default=700)
    ap.add_argument("--rooms", type=int, default=1024)
    ap.add_argument("--steps", type=int, default=64)
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--out", default=str(OUT))
    args = ap.parse_args()
    dev = "cuda" if torch.cuda.is_available() else "cpu"
    torch.manual_seed(args.seed)
    env = Rooms(args.rooms, dev, args.seed)
    actor, critic = net(2).to(dev), net(1).to(dev)
    log_std = nn.Parameter(torch.full((2,), -0.5, device=dev))
    params = [*actor.parameters(), *critic.parameters(), log_std]
    opt = torch.optim.Adam(params, 3e-4, eps=1e-5)
    gamma, lam, t0 = 0.995, 0.95, time.time()
    obs = env.observe()
    tally = torch.zeros(3, device=dev)
    for it in range(args.iters):
        opt.param_groups[0]["lr"] = 3e-4 * (1 - 0.9 * it / args.iters)
        S, A, LP, RW, D, V = [], [], [], [], [], []
        with torch.no_grad():
            for _ in range(args.steps):
                dist = torch.distributions.Normal(actor(obs), log_std.exp())
                a = dist.sample()
                v, w, clipped = command(a)
                jerk = (clipped - env.last).abs().sum(-1)
                arrived, hit, timeout, gain, blocked = env.step(v, w, clipped)
                reward = 0.05 * gain + 10.0 * arrived - 25.0 * hit - 2.0 * timeout - 0.02 - 0.02 * jerk
                reward -= 0.03 * blocked + 0.06 * ((8 - env.gap).clamp(min=0) / 8)
                done = arrived | hit | timeout
                S.append(obs), A.append(a), LP.append(dist.log_prob(a).sum(-1)), RW.append(reward)
                D.append(done.float()), V.append(critic(obs)[:, 0])
                tally += torch.stack([arrived.sum(), hit.sum(), timeout.sum()])
                if done.any():
                    env.reset(done.nonzero()[:, 0])
                obs = env.observe()
            nxt, adv, gae = critic(obs)[:, 0], [], 0.0
            for t in reversed(range(args.steps)):
                delta = RW[t] + gamma * nxt * (1 - D[t]) - V[t]
                gae = delta + gamma * lam * (1 - D[t]) * gae
                adv.append(gae)
                nxt = V[t]
            adv = torch.stack(adv[::-1]).flatten()
        s, a, lp, val = torch.cat(S), torch.cat(A), torch.cat(LP), torch.cat(V)
        ret = adv + val
        adv = (adv - adv.mean()) / (adv.std() + 1e-8)
        for _ in range(4):
            for b in torch.randperm(len(s), device=dev).chunk(4):
                dist = torch.distributions.Normal(actor(s[b]), log_std.exp())
                ratio = (dist.log_prob(a[b]).sum(-1) - lp[b]).exp()
                pi = -torch.minimum(ratio * adv[b], ratio.clamp(0.8, 1.2) * adv[b]).mean()
                vf = (critic(s[b])[:, 0] - ret[b]).pow(2).mean()
                loss = pi + 0.5 * vf - 0.002 * (1 - it / args.iters) * dist.entropy().sum(-1).mean()
                opt.zero_grad()
                loss.backward()
                nn.utils.clip_grad_norm_(params, 0.5)
                opt.step()
        if it % 25 == 24:
            share = (tally / tally.sum().clamp(min=1)).tolist()
            hours = (it + 1) * args.rooms * args.steps * DT / 3600
            print(
                f"{it + 1:4d}  arrived {share[0]:.3f}  hit {share[1]:.3f}  too slow {share[2]:.3f}  "
                f"{hours:.0f} h driven in {time.time() - t0:.0f} s  "
                f"random part {log_std.exp().mean().item():.2f}",
                flush=True,
            )
            tally.zero_()
            save(actor, args.out)  # a stopped run still leaves something to compare
    print("saved", args.out)


if __name__ == "__main__":
    main()
