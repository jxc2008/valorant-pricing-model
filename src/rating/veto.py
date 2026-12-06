"""Veto model (research): probability of every pick/ban sequence before the veto, and from it the
distribution of the maps played. NOT wired into live_theo or src/quoting.

Each ban or pick is a conditional-logit choice over the maps still available:

  ban  by X:  u(m) = b_adv * (-adv_X(m)) + b_own * ban_X(m)  + b_opp * pick_Y(m)
  pick by X:  u(m) = p_adv *   adv_X(m)  + p_own * pick_X(m) + p_opp * ban_Y(m)

  adv_X(m)   logit P(X beats Y on map m), pre-match, from the rating engine (no pick bonus)
  pick_X(m)  log of X's shrunk, time-decayed share of its picks that went to m (ban_X likewise)

The last map is the decider. Formats (vlr order, X = first actor):
  BO3: X ban, Y ban, X pick, Y pick, X ban, Y ban, decider      -> maps: X pick, Y pick, decider
  BO5: X ban, Y ban, X pick, Y pick, X pick, Y pick, decider    -> maps: 4 picks in order, decider
"""
from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass, field

import numpy as np

ORDER = {3: ("ban", "ban", "pick", "pick", "ban", "ban"), 5: ("ban", "ban", "pick", "pick", "pick", "pick")}
N_FEAT = 3


@dataclass
class VetoParams:
    ban: tuple[float, float, float] = (0.0, 0.0, 0.0)   # b_adv, b_own, b_opp
    pick: tuple[float, float, float] = (0.0, 0.0, 0.0)  # p_adv, p_own, p_opp


@dataclass
class History:
    """Time-decayed pick/ban counts per team and map, shrunk to the league share."""

    half_life: float = 180.0
    shrink: float = 4.0
    counts: dict = field(default_factory=lambda: defaultdict(float))   # (team, act, map) -> weight
    totals: dict = field(default_factory=lambda: defaultdict(float))   # (team, act) -> weight
    league: dict = field(default_factory=lambda: defaultdict(float))   # (act, map) -> weight
    league_tot: dict = field(default_factory=lambda: defaultdict(float))
    t_last: dict = field(default_factory=dict)

    def _decay(self, key: tuple, t: float) -> float:
        last = self.t_last.get(key)
        return 1.0 if last is None else 0.5 ** ((t - last) / self.half_life)

    def share(self, team: int, act: str, mp: str, t: float, pool: tuple[str, ...]) -> float:
        """log shrunk share of `team`'s `act`s that went to `mp` (pool-restricted league base)."""
        lt = sum(self.league[(act, m)] for m in pool) or 1.0
        base = (self.league[(act, mp)] + 0.5) / (lt + 0.5 * len(pool))
        k = self._decay((team, act), t)
        c, n = self.counts[(team, act, mp)] * k, self.totals[(team, act)] * k
        return math.log((c + self.shrink * base) / (n + self.shrink))

    def add(self, steps: list[tuple[int, str, str]], t: float) -> None:
        for team, act, mp in steps:
            k = self._decay((team, act), t)
            for key in [kk for kk in self.counts if kk[0] == team and kk[1] == act]:
                self.counts[key] *= k
            self.totals[(team, act)] = self.totals[(team, act)] * k + 1.0
            self.counts[(team, act, mp)] += 1.0
            self.t_last[(team, act)] = t
            self.league[(act, mp)] += 1.0
            self.league_tot[act] += 1.0


def shares(hist: History, teams: tuple[int, int], pool: tuple[str, ...], t: float) -> dict:
    """Pre-match history features for both teams: (team, act, map) -> log shrunk share."""
    return {(x, act, m): hist.share(x, act, m, t, pool) for x in teams for act in ("ban", "pick") for m in pool}


def features(act: str, x: int, y: int, mp: str, adv: dict, sh: dict) -> np.ndarray:
    """Feature vector for team x choosing map mp (adv: (team, map) -> logit P(team beats other))."""
    if act == "ban":
        return np.array([-adv[(x, mp)], sh[(x, "ban", mp)], sh[(y, "pick", mp)]])
    return np.array([adv[(x, mp)], sh[(x, "pick", mp)], sh[(y, "ban", mp)]])


def choice_probs(act: str, x: int, y: int, remaining: tuple[str, ...], adv: dict, sh: dict,
                 vp: VetoParams) -> np.ndarray:
    w = np.array(vp.ban if act == "ban" else vp.pick)
    u = np.array([features(act, x, y, m, adv, sh) @ w for m in remaining])
    u -= u.max()
    e = np.exp(u)
    return e / e.sum()


def sequence_dist(best_of: int, first: int, second: int, pool: tuple[str, ...], adv: dict, sh: dict,
                  vp: VetoParams) -> dict[tuple[str, ...], float]:
    """P(maps played, in order) before the veto: {(map1, map2, ..., decider): prob}."""
    order = ORDER[best_of]
    out: dict[tuple[str, ...], float] = defaultdict(float)
    cache: dict = {}

    def probs(step: int, remaining: tuple[str, ...]) -> np.ndarray:
        key = (step, remaining)
        if key not in cache:
            x, y = (first, second) if step % 2 == 0 else (second, first)
            cache[key] = choice_probs(order[step], x, y, remaining, adv, sh, vp)
        return cache[key]

    def rec(step: int, remaining: tuple[str, ...], picks: tuple[str, ...], p: float) -> None:
        if step == len(order):
            if len(remaining) == 1:
                out[picks + remaining] += p
            return
        pr = probs(step, remaining)
        for i, m in enumerate(remaining):
            if pr[i] < 1e-9:
                continue
            rest = remaining[:i] + remaining[i + 1:]
            rec(step + 1, rest, picks + ((m,) if order[step] == "pick" else ()), p * pr[i])

    rec(0, tuple(sorted(pool)), (), 1.0)
    return dict(out)


def fit(decisions: list[tuple[str, list[np.ndarray], int]], l2: float = 1e-3, iters: int = 50
        ) -> tuple[np.ndarray, float]:
    """Conditional-logit MLE for one action type. decisions: (act, [feature rows per option], chosen idx).
    Returns (weights, mean log loss)."""
    k = len(decisions[0][1][0]) if decisions else N_FEAT
    w = np.zeros(k)
    for _ in range(iters):
        g = -l2 * w
        H = -l2 * np.eye(k)
        for _, X, c in decisions:
            Xa = np.array(X)
            u = Xa @ w
            u -= u.max()
            p = np.exp(u) / np.exp(u).sum()
            mu = p @ Xa
            g += Xa[c] - mu
            H -= (Xa * p[:, None]).T @ Xa - np.outer(mu, mu)
        step = np.linalg.solve(H, g)
        w -= step
        if np.abs(step).max() < 1e-8:
            break
    return w, mean_ll(decisions, w)


def mean_ll(decisions: list[tuple[str, list[np.ndarray], int]], w: np.ndarray) -> float:
    tot = 0.0
    for _, X, c in decisions:
        u = np.array(X) @ w
        u -= u.max()
        tot -= u[c] - math.log(np.exp(u).sum())
    return tot / max(1, len(decisions))
