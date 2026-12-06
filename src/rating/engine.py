"""Dynamic rating engine (research). NOT wired into live_theo or src/quoting.

State (all Gaussian, round-logit units, kept as independent marginals Glicko-style):
  player strength       theta_p      team strength = mean over its current five
  region offset         rho_r        identified by cross-region (international) maps
  tier offset           tau_t        tier-2 vs tier-1 (inactive until tier-2 data is loaded)
  team x map offset     gamma_(t,m)  map-pool specialisation, strongly shrunk
  league map side       delta_m      attack advantage on map m

Round model for team A attacking against B on map m:
  logit P(A wins round) = S_A - S_B + gamma_A,m - gamma_B,m + delta_m      (A defending: -delta_m)
  S_X = mean(theta over X's five) + rho_region(X) + tau_tier(X)

After every map the involved states get a Laplace (Newton) update from the per-half round
counts, with the round likelihood down-weighted by ``kappa`` (rounds within a map are not
independent). Variances inflate with time (``q_*`` per day), at season boundaries
(``v_offseason``) and start wide for new players (``v0_player``); a new player's prior mean is
``w_newplayer`` x the mean of his known teammates.

Pre-match output: for each map, the mean/variance of the strength difference d and delta_m,
which the caller turns into round probabilities for the production map DP (see dp_table.py).

v3 extensions (PRICING_SPEC §2), all off at the defaults so (b) is reproduced exactly:
  team offset   c_X        S_X gains + c_X when ``v0_team > 0``. When X's five changes, by share
                           ``churn`` of players replaced: mu *= (1 - churn), var += churn * v0_team
                           (capped at v0_team). Drift ``q_team`` per day, plus ``v_offseason``.
  stats tilt               after each map's Newton step, within each side's five (zero-sum, so the
                           team total set by the round results is unchanged):
                             theta_p += tilt_rate * [tilt_scale * (s_p - mean s) - (theta_p - mean theta)]
                           s_p = the player's per-map performance (caller-supplied; agent-adjusted
                           vlr rating). Bounded: relative ratings relax toward tilt_scale x relative form.
v3 fixes (rebuilt-roster audit, all off at the defaults):
  newcomer prior   a player with no tier-1 state starts at
                     w_newplayer x mean(known teammates) + newcomer_mu + w_t2 x t2_prior[player]
                   (t2_prior: caller-supplied tier-2 signal, centred; missing -> 0)
  season shrink    at a season boundary a player's mean is pulled toward 0 by ``season_shrink``
  rebuild penalty  S_X -= rebuild_pen x mean over the five of "newness", newness = 1 when a player
                   has not played for this team before, decaying linearly to 0 over ``rebuild_days``
                   since he joined it (a fixed offset in the round logit, not a learned state)
  side lean        team attack/defence lean sigma_X (v0_side > 0): A attacking gets + sigma_A + sigma_B on
                   top of delta_m (B defending contributes its defence weakness), A defending the negative.
                   Learned per team like delta_m, drifting q_side per day.
  pick bonus       the team that picked the map gets + pick_bonus on every round logit of that map
                   (caller passes pick = +1 A picked, -1 B picked, 0 decider/unknown); fixed, tuned offline
  early boost      the round-likelihood weight kappa is multiplied by 1 + early_boost x (1 - n/early_maps)
                   while the teams have played n < early_maps maps that season (mean over the two teams)
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

import numpy as np


@dataclass(frozen=True)
class EngineParams:
    v0_player: float = 0.08
    q_player: float = 2e-4
    v_offseason: float = 0.02
    w_newplayer: float = 0.5
    v0_region: float = 0.04
    q_region: float = 2e-5
    v0_teammap: float = 0.01
    q_teammap: float = 2e-5
    v0_map: float = 0.01
    v0_tier: float = 0.25
    kappa: float = 0.5
    newton_steps: int = 2
    v0_team: float = 0.0
    q_team: float = 0.0
    tilt_rate: float = 0.0
    tilt_scale: float = 1.0
    newcomer_mu: float = 0.0
    w_t2: float = 0.0
    season_shrink: float = 0.0
    rebuild_pen: float = 0.0
    rebuild_days: float = 120.0
    early_boost: float = 0.0
    early_maps: int = 10
    v0_side: float = 0.0
    pick_bonus: float = 0.0
    q_side: float = 0.0


@dataclass
class _State:
    mu: float
    var: float
    t: float          # day of last update
    season: int


@dataclass
class Team:
    """A side in a map: its current five, region, tier and team id."""

    team_id: int
    five: tuple[int, ...]
    region: str
    tier: int = 1


@dataclass
class Engine:
    p: EngineParams = field(default_factory=EngineParams)
    players: dict[int, _State] = field(default_factory=dict)
    regions: dict[str, _State] = field(default_factory=dict)
    tiers: dict[int, _State] = field(default_factory=dict)
    teammap: dict[tuple[int, str], _State] = field(default_factory=dict)
    maps: dict[str, _State] = field(default_factory=dict)
    teams: dict[int, _State] = field(default_factory=dict)
    team_five: dict[int, tuple[int, ...]] = field(default_factory=dict)
    t2_prior: dict[int, float] = field(default_factory=dict)
    player_team: dict[int, tuple[int, float]] = field(default_factory=dict)  # player -> (team, join day)
    season_maps: dict[tuple[int, int], int] = field(default_factory=dict)    # (team, season) -> maps
    sides: dict[int, _State] = field(default_factory=dict)                   # team -> attack lean

    # ------------------------------------------------------------------ priors / time
    def _cap_v0(self, kind: str) -> float:
        return {"player": self.p.v0_player, "region": self.p.v0_region, "tier": self.p.v0_tier,
                "teammap": self.p.v0_teammap, "map": self.p.v0_map, "team": self.p.v0_team,
                "side": self.p.v0_side}[kind]

    def _q(self, kind: str) -> float:
        return {"player": self.p.q_player, "region": self.p.q_region, "tier": 0.0,
                "teammap": self.p.q_teammap, "map": 1e-6, "team": self.p.q_team, "side": self.p.q_side}[kind]

    def _peek(self, kind: str, s: _State | None, t: float, season: int,
              new_mu: float = 0.0) -> tuple[float, float]:
        """(mu, var) as of time t, without mutating the stored state."""
        v0 = self._cap_v0(kind)
        if s is None:
            return new_mu, v0
        var = s.var + self._q(kind) * max(0.0, t - s.t)
        mu = s.mu
        if kind in ("player", "team") and season > s.season:
            var += self.p.v_offseason
            if kind == "player":
                mu *= 1.0 - self.p.season_shrink
        return mu, min(var, v0 if kind != "player" else max(v0, s.var))

    def _rebuild(self, side: Team, t: float) -> float:
        """Rebuild penalty for this five at time t (>= 0; subtracted from S_X)."""
        if self.p.rebuild_pen == 0:
            return 0.0
        new = 0.0
        for q in side.five:
            pt = self.player_team.get(q)
            if pt is None or pt[0] != side.team_id:
                new += 1.0
            else:
                new += max(0.0, 1.0 - (t - pt[1]) / self.p.rebuild_days)
        return self.p.rebuild_pen * new / len(side.five)

    def _peek_team(self, side: Team, t: float, season: int) -> tuple[float, float]:
        """Team offset as of t for this five: partial reset by the share of the five replaced."""
        mu, var = self._peek("team", self.teams.get(side.team_id), t, season)
        prev = self.team_five.get(side.team_id)
        if prev is not None:
            churn = 1.0 - len(set(prev) & set(side.five)) / len(side.five)
            if churn > 0:
                mu *= 1.0 - churn
                var = min(self.p.v0_team, var + churn * self.p.v0_team)
        return mu, var

    def _new_player_mu(self, five: tuple[int, ...], t: float, season: int) -> float:
        known = [self._peek("player", self.players[q], t, season)[0] for q in five if q in self.players]
        return self.p.w_newplayer * (sum(known) / len(known)) if known else 0.0

    def _components(self, side: Team, sign: float, map_name: str, t: float, season: int
                    ) -> list[tuple[str, object, float, float, float]]:
        """(kind, key, coef, mu, var) for one side's strength terms on this map."""
        out: list[tuple[str, object, float, float, float]] = []
        nm = self._new_player_mu(side.five, t, season)
        for q in side.five:
            mu, var = self._peek("player", self.players.get(q), t, season,
                                 nm + self.p.newcomer_mu + self.p.w_t2 * self.t2_prior.get(q, 0.0))
            out.append(("player", q, sign / len(side.five), mu, var))
        mu, var = self._peek("region", self.regions.get(side.region), t, season)
        out.append(("region", side.region, sign, mu, var))
        if side.tier != 1:
            mu, var = self._peek("tier", self.tiers.get(side.tier), t, season)
            out.append(("tier", side.tier, sign, mu, var))
        if self.p.v0_teammap > 0:
            mu, var = self._peek("teammap", self.teammap.get((side.team_id, map_name)), t, season)
            out.append(("teammap", (side.team_id, map_name), sign, mu, var))
        if self.p.v0_team > 0:
            mu, var = self._peek_team(side, t, season)
            out.append(("team", side.team_id, sign, mu, var))
        return out

    # ------------------------------------------------------------------ strength readout
    def strength(self, side: Team, t: float, season: int) -> tuple[float, float]:
        """Map-neutral strength S_X (mean, var) as of t: mean player theta + team offset + region
        (+ tier). Team x map offsets are excluded (they are map-specific)."""
        comps = [c for c in self._components(side, 1.0, "", t, season) if c[0] != "teammap"]
        return (float(sum(c * m for _, _, c, m, _ in comps)) - self._rebuild(side, t),
                float(sum(c * c * v for _, _, c, _, v in comps)))

    @staticmethod
    def _merge(comps: list[tuple[str, object, float, float, float]]
               ) -> tuple[list[tuple[str, object]], np.ndarray, np.ndarray, np.ndarray]:
        """Collapse duplicate states (same region on both sides cancels)."""
        idx: dict[tuple[str, object], int] = {}
        keys: list[tuple[str, object]] = []
        coef: list[float] = []
        mu: list[float] = []
        var: list[float] = []
        for kind, key, c, m, v in comps:
            k = (kind, key)
            if k in idx:
                coef[idx[k]] += c
                continue
            idx[k] = len(keys)
            keys.append(k)
            coef.append(c)
            mu.append(m)
            var.append(v)
        return keys, np.array(coef), np.array(mu), np.array(var)

    # ------------------------------------------------------------------ prediction
    def predict_map(self, a: Team, b: Team, map_name: str, t: float, season: int, pick: int = 0
                    ) -> tuple[float, float, float, float]:
        """(d_mean, d_var, delta_mean, delta_var): A-minus-B strength difference and the map's
        attack offset, both in round-logit units, as of time t (pre-match)."""
        comps = self._components(a, 1.0, map_name, t, season) + self._components(b, -1.0, map_name, t, season)
        _, coef, mu, var = self._merge(comps)
        dm, dv = self._peek("map", self.maps.get(map_name), t, season)
        off = self._rebuild(b, t) - self._rebuild(a, t) + self.p.pick_bonus * pick
        if self.p.v0_side > 0:
            for x in (a, b):
                sm, sv = self._peek("side", self.sides.get(x.team_id), t, season)
                dm, dv = dm + sm, dv + sv
        return float(coef @ mu) + off, float((coef ** 2) @ var), dm, dv

    # ------------------------------------------------------------------ update
    def update_map(self, a: Team, b: Team, map_name: str, t: float, season: int,
                   a_atk: tuple[int, int], a_def: tuple[int, int],
                   perf: dict[int, float] | None = None, pick: int = 0) -> None:
        """Update from one map. a_atk = (rounds A won while attacking, rounds A attacked),
        a_def likewise for A defending. Regulation rounds only. ``perf``: player -> per-map
        performance for the stats tilt (used only when tilt_rate > 0 and a side's five is complete)."""
        comps = self._components(a, 1.0, map_name, t, season) + self._components(b, -1.0, map_name, t, season)
        dm, dv = self._peek("map", self.maps.get(map_name), t, season)
        comps.append(("map", map_name, 0.0, dm, dv))
        if self.p.v0_side > 0:
            for x in (a, b):
                sm, sv = self._peek("side", self.sides.get(x.team_id), t, season)
                comps.append(("side", x.team_id, 0.0, sm, sv))
        keys, coef, mu0, var0 = self._merge(comps)
        j_side = [j for j, kk in enumerate(keys) if kk[0] in ("map", "side")]
        halves = []
        for (k, n), dsign in ((a_atk, 1.0), (a_def, -1.0)):
            if n > 0:
                h = coef.copy()
                h[j_side] = dsign
                halves.append((h, float(k), float(n)))
        if not halves:
            return
        off = self._rebuild(b, t) - self._rebuild(a, t) + self.p.pick_bonus * pick
        kap = self.p.kappa
        if self.p.early_boost > 0:
            fr = [max(0.0, 1.0 - self.season_maps.get((x.team_id, season), 0) / self.p.early_maps) for x in (a, b)]
            kap *= 1.0 + self.p.early_boost * sum(fr) / 2
        prec0 = 1.0 / var0
        m = mu0.copy()
        H = np.diag(prec0)
        for _ in range(self.p.newton_steps):
            g = -prec0 * (m - mu0)
            H = np.diag(prec0)
            for h, k, n in halves:
                pr = 1.0 / (1.0 + math.exp(-(float(h @ m) + off)))
                g += kap * h * (k - n * pr)
                H += kap * n * pr * (1 - pr) * np.outer(h, h)
            m = m + np.linalg.solve(H, g)
        post_var = np.diag(np.linalg.inv(H))
        store = {"player": self.players, "region": self.regions, "tier": self.tiers,
                 "teammap": self.teammap, "map": self.maps, "team": self.teams, "side": self.sides}
        for (kind, key), mu_new, v_new in zip(keys, m, post_var, strict=True):
            store[kind][key] = _State(float(mu_new), float(v_new), t, season)  # type: ignore[index]
        if self.p.v0_team > 0:
            self.team_five[a.team_id], self.team_five[b.team_id] = a.five, b.five
        for side in (a, b):
            for q in side.five:
                pt = self.player_team.get(q)
                if pt is None or pt[0] != side.team_id:
                    self.player_team[q] = (side.team_id, t)
            key = (side.team_id, season)
            self.season_maps[key] = self.season_maps.get(key, 0) + 1
        if self.p.tilt_rate > 0 and perf:
            for side in (a, b):
                if all(q in perf for q in side.five):
                    s_bar = sum(perf[q] for q in side.five) / len(side.five)
                    th_bar = sum(self.players[q].mu for q in side.five) / len(side.five)
                    for q in side.five:
                        st = self.players[q]
                        st.mu += self.p.tilt_rate * (self.p.tilt_scale * (perf[q] - s_bar) - (st.mu - th_bar))
