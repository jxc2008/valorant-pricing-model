"""Team-strength timeline for 2026, walk-forward: tune on 2024-25 only, freeze, then predict and update
through 2026 (no 2026 tuning). Research only; touches nothing in src/quoting or src/main.py.

Model: src/rating/engine.py with the v3 extensions (team offset with churn reset, player-stats tilt).
Starting point = frozen (b) parameters (rating_eval.json params_b, tuned on 2024-25). The four new
parameters are chosen by coordinate descent on 2024-25 map log loss (2023 = burn-in), then one more
pass over all parameters. 2026 is never used for any choice.

Strength readout per team per 2026 match day (before that day's matches):
  S_X = mean player theta over its five + team offset + region offset  (round-logit units)
  five = the five it last fielded in 2026; before its first 2026 match, the five it fielded in that
         first match (the announced roster: lineup information, not results).
  rel = S_X - mean S over all 2026 tier-1 teams on that day
  p_map / p_bo3 = P(beat an average 2026 tier-1 team) on a neutral map / BO3, via the production map DP.

Also scores every 2026 match pre-match (series + map log loss) for v3, frozen (b), and, where cached
locally, the Pinnacle Shin close (thunderedge research/cache/hist/pin_close_2026_shin.json, gitignored).

Usage: python scripts/strength_timeline.py --db ../thunderedge/data/valorant_stats.db \
          --out ../thunderedge/research/out/strength_timeline.json
"""
from __future__ import annotations

import argparse
import json
import math
import sqlite3
import sys
import time
from collections import defaultdict
from dataclasses import asdict, replace
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from scripts.rating_eval import boot, load  # noqa: E402
from scripts.walkforward_eval import ll, load_matches, series_p  # noqa: E402
from src.rating.dp_table import MapTable  # noqa: E402
from src.rating.engine import Engine, EngineParams, Team  # noqa: E402

TRAIN, TEST = (2024, 2025), 2026
GRID_NEW = {
    "v0_team": [0.0, 0.005, 0.01, 0.03, 0.1],
    "q_team": [0.0, 1e-4, 5e-4, 2e-3],
    "tilt_rate": [0.0, 0.02, 0.05, 0.1, 0.2],
    "tilt_scale": [0.25, 0.5, 1.0, 2.0],
}
GRID_OLD = {
    "kappa": [0.15, 0.3, 0.5, 0.8],
    "v0_player": [0.05, 0.1, 0.2],
    "q_player": [2e-4, 8e-4, 3e-3],
    "v_offseason": [0.0, 0.02, 0.05],
    "w_newplayer": [0.0, 0.5, 0.8],
}
PIN = Path(__file__).resolve().parents[2] / "thunderedge" / "research" / "cache" / "hist" / "pin_close_2026_shin.json"


# ---------------------------------------------------------------------------------- data
def load_perf(db: str) -> dict:
    """game -> {player: rating2 - agent baseline}. Agent baselines use seasons strictly before the
    map's season (2023, the burn-in, uses itself); unknown agents fall back to the overall mean."""
    con = sqlite3.connect(db)
    rows = con.execute("""SELECT p.game_id, p.player_id, p.agent, p.rating2, rm.season
                          FROM player_map_stats_v2 p JOIN research_matches rm USING(match_id)
                          WHERE p.rating2 IS NOT NULL""").fetchall()
    by_season: dict = defaultdict(lambda: defaultdict(list))
    for _, _, ag, r, s in rows:
        by_season[s][(ag or "").lower()].append(r)
    base: dict = {}
    seasons = sorted(by_season)
    for s in seasons:
        prior = [x for x in seasons if x < s] or [s]
        pooled: dict = defaultdict(list)
        for x in prior:
            for ag, v in by_season[x].items():
                pooled[ag].extend(v)
        allv = [r for v in pooled.values() for r in v]
        base[s] = ({ag: float(np.mean(v)) for ag, v in pooled.items() if len(v) >= 30}, float(np.mean(allv)))
    perf: dict = defaultdict(dict)
    for g, pid, ag, r, s in rows:
        tab, overall = base[s]
        perf[g][int(pid)] = float(r) - tab.get((ag or "").lower(), overall)
    return perf


def load_meta(db: str) -> dict:
    con = sqlite3.connect(db)
    teams = {t: {"name": n, "tag": tg, "region": r} for t, n, tg, r in con.execute(
        "SELECT team_id, name, tag, home_region FROM teams")}
    events = {e: {"name": n, "intl": int(i or 0)} for e, n, i in con.execute(
        "SELECT event_id, name, is_international FROM events")}
    return {"teams": teams, "events": events}


# ---------------------------------------------------------------------------------- run
def load_t2(path: Path) -> dict[int, float]:
    """Tier-2 newcomer signal: the tier-2 engine's pre-debut player mean, centred on the mean over players
    who debuted in 2025 (so 2026 debutants do not set the centre). Pre-debut data only."""
    if not path.exists():
        return {}
    rows = json.loads(path.read_text())["rows"]
    c = float(np.mean([r["mu"] for r in rows if r["first_t1_season"] == 2025]))
    return {int(r["player_id"]): float(r["mu"]) - c for r in rows}


def load_picks(db: str) -> dict[tuple[int, str], int]:
    """(match_id, map) -> team id that picked it: parsed veto text, falling back to map_results.picked_by_id."""
    from scripts.veto_parse import parse_veto  # noqa: PLC0415
    con = sqlite3.connect(db)
    tag = dict(con.execute("SELECT team_id, tag FROM teams"))
    out: dict = {(mid, n): pb for mid, n, pb in con.execute(
        "SELECT match_id, map_name, picked_by_id FROM map_results WHERE picked_by_id IS NOT NULL")}
    for mid, text, t1, t2 in con.execute("SELECT match_id, veto_text, team1_id, team2_id FROM research_matches"):
        v = parse_veto(text or "", {t1: tag.get(t1), t2: tag.get(t2)})
        if v is not None:
            for t, m in v.picks():
                out.setdefault((mid, m), t)
    return out


def run(D: dict, perf: dict, params: EngineParams, table: MapTable, eval_ms: dict, until: int,
        snap_season: int | None = None, t2: dict | None = None, picks: dict | None = None) -> tuple[dict, list]:
    """Chronological walk: predict each eval match from the pre-match state, then update on its maps.
    With snap_season, also snapshot every team of that season at each new match day."""
    eng = Engine(params)
    eng.t2_prior = t2 or {}
    pred: dict = {}
    snaps: list = []
    last_five: dict = {}
    first_five: dict = {}
    season_teams: set = set()
    if snap_season is not None:
        for m in D["matches"]:
            if m["season"] == snap_season and m["games"]:
                for t in (m["a"], m["b"]):
                    f = D["fives"].get((m["games"][0][0], t))
                    if f and t not in first_five and D["region"].get(t):
                        first_five[t] = f
                        season_teams.add(t)
    day = None
    for m in D["matches"]:
        if m["season"] > until:
            break
        a, b = m["a"], m["b"]
        ra, rb = D["region"].get(a), D["region"].get(b)
        if ra is None or rb is None or not m["games"]:
            continue
        if snap_season is not None and m["season"] == snap_season and math.floor(m["t"]) != day:
            day = math.floor(m["t"])
            snaps.append(snapshot(eng, D, table, day, snap_season, season_teams, last_five, first_five))
        g0 = m["games"][0][0]
        fa, fb = D["fives"].get((g0, a)), D["fives"].get((g0, b))
        em = eval_ms.get(m["match_id"])
        if em is not None and fa and fb:
            A, B = Team(a, fa, ra), Team(b, fb, rb)
            pm = {}
            for mp in em["pool"]:
                d, dv, dl, _ = eng.predict_map(A, B, mp, m["t"], m["season"], pick_sign(picks, m, mp))
                pm[mp] = table.map_p(d, dv, dl)
            pred[m["match_id"]] = {"series": series_p([pm[x] for x in em["pool"]], em["best_of"]), "maps": pm}
        for g, mp, (k1, n1, k2, n2) in m["games"]:
            f1, f2 = D["fives"].get((g, a)), D["fives"].get((g, b))
            if f1 and f2 and n1 + n2 > 0:
                eng.update_map(Team(a, f1, ra), Team(b, f2, rb), mp, m["t"], m["season"], (k1, n1), (k2, n2),
                               perf.get(g), pick_sign(picks, m, mp))
                if m["season"] == snap_season:
                    last_five[a], last_five[b] = f1, f2
    if snap_season is not None and day is not None:  # end of season, after the last day's matches
        snaps.append(snapshot(eng, D, table, day + 1, snap_season, season_teams, last_five, first_five))
    return pred, snaps


def pick_sign(picks: dict | None, m: dict, mp: str) -> int:
    pb = picks.get((m["match_id"], mp)) if picks else None
    return 1 if pb == m["a"] else -1 if pb == m["b"] else 0


def snapshot(eng: Engine, D: dict, table: MapTable, day: int, season: int, teams: set,
             last_five: dict, first_five: dict) -> dict:
    S = {}
    for t in teams:
        five = last_five.get(t, first_five[t])
        S[t] = eng.strength(Team(t, five, D["region"][t]), float(day), season)
    ref = float(np.mean([s[0] for s in S.values()]))
    out = {}
    for t, (mu, var) in S.items():
        pm = table.map_p(mu - ref, var, 0.0)
        out[t] = {"rel": mu - ref, "sd": math.sqrt(var), "p_map": pm, "p_bo3": series_p([pm] * 3, 3)}
    return {"day": day, "teams": out}


# ---------------------------------------------------------------------------------- scoring
def map_ll(pred: dict, eval_ms: dict, seasons) -> float:
    ps, ys = [], []
    for mid, o in pred.items():
        em = eval_ms[mid]
        if em["season"] in seasons:
            for name, ya in em["maps"]:
                if name in o["maps"]:
                    ps.append(o["maps"][name])
                    ys.append(ya)
    return float(np.mean(ll(np.array(ps), np.array(ys))))


def coord_descent(score, base: EngineParams, grid: dict, label: str) -> tuple[EngineParams, float, list]:
    best, best_s = base, score(base)
    log = [(asdict(best), best_s)]
    print(f"[{label}] start {best_s:.5f}", flush=True)
    for k, vals in grid.items():
        for v in vals:
            if getattr(best, k) == v:
                continue
            cand = replace(best, **{k: v})
            s = score(cand)
            log.append((asdict(cand), s))
            if s < best_s - 1e-6:
                best, best_s = cand, s
        print(f"[{label}] {k} -> {getattr(best, k)}  {best_s:.5f}", flush=True)
    return best, best_s, log


def score_2026(preds: dict, eval_ms: dict, pin: dict) -> dict:
    rows = []
    for mid, em in eval_ms.items():
        if em["season"] != TEST or any(mid not in p for p in preds.values()):
            continue
        rows.append({"match_id": mid, "event_id": em["event_id"], "y": em["y"], "maps": em["maps"],
                     **{k: p[mid] for k, p in preds.items()}, "pin": pin.get(str(mid))})

    def sll(key):
        return lambda rs: float(np.mean([ll(np.array([r[key]["series"] if key != "pin" else r["pin"]]),
                                            np.array([r["y"]]))[0] for r in rs]))

    def mll(key):
        def f(rs):
            v = [ll(np.array([r[key]["maps"][n]]), np.array([y]))[0] for r in rs for n, y in r["maps"]
                 if n in r[key]["maps"]]
            return float(np.mean(v))
        return f

    def acc(key):
        return lambda rs: float(np.mean([(r[key]["series"] > 0.5) == (r["y"] == 1) for r in rs]))

    def diff(k1, k2, fn):
        return lambda rs: fn(k1)(rs) - fn(k2)(rs)

    keys = list(preds)
    out = {"n_matches": len(rows), "n_events": len({r["event_id"] for r in rows}), "coin_flip": math.log(2)}
    for k in keys:
        out[k] = {"series_ll": boot(sll(k), rows), "map_ll": boot(mll(k), rows), "accuracy": boot(acc(k), rows)}
    out["v3_minus_b"] = {"series_ll": boot(diff("v3", "b", sll), rows), "map_ll": boot(diff("v3", "b", mll), rows)}
    pr = [r for r in rows if r["pin"] is not None]
    out["with_pinnacle"] = {"n": len(pr), "n_events": len({r["event_id"] for r in pr}),
                            **{k: boot(sll(k), pr) for k in (*keys, "pin")},
                            "v3_minus_pin": boot(diff("v3", "pin", sll), pr),
                            "b_minus_pin": boot(diff("b", "pin", sll), pr)}
    return out


# ---------------------------------------------------------------------------------- main
def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--params-b", default=None, help="rating_eval.json holding params_b (default: next to --out)")
    ap.add_argument("--params", default=None, help="JSON with {'params': {...}}: skip tuning, use these")
    ap.add_argument("--t2", default=None, help="t2_player_priors.json (newcomer tier-2 signal)")
    a = ap.parse_args()
    t0 = time.time()
    D = load(a.db)
    perf = load_perf(a.db)
    meta = load_meta(a.db)
    ms = load_matches(a.db)
    eval_ms = {m["match_id"]: m for m in ms}
    for m in D["matches"]:
        if m["match_id"] in eval_ms:
            eval_ms[m["match_id"]].update(event_id=m["event_id"], t=m["t"])
    table = MapTable()
    pb_path = Path(a.params_b) if a.params_b else Path(a.out).with_name("rating_eval.json")
    pb = EngineParams(**json.loads(pb_path.read_text())["params_b"])
    print(f"loaded ({time.time() - t0:.0f}s)", flush=True)

    def score(p: EngineParams) -> float:
        return map_ll(run(D, perf, p, table, eval_ms, until=2025, t2=t2, picks=picks)[0], eval_ms, TRAIN)

    t2 = load_t2(Path(a.t2)) if a.t2 else {}
    picks = load_picks(a.db)
    ckpt = Path(a.out).with_suffix(".tuning.json")
    if a.params:
        p3, log = EngineParams(**json.loads(Path(a.params).read_text())["params"]), []
    elif ckpt.exists():
        c = json.loads(ckpt.read_text())
        p3, log = EngineParams(**c["p3"]), c["log"]
        print("reusing tuning checkpoint", flush=True)
    else:
        p3, s1, log1 = coord_descent(score, pb, GRID_NEW, "new")
        p3, s2, log2 = coord_descent(score, p3, GRID_OLD, "all")
        log = log1 + log2
        ckpt.write_text(json.dumps({"p3": asdict(p3), "log": log}))
    train_ll = {"b": score(pb), "v3": score(p3)}
    print(f"2024-25 map LL  b {train_ll['b']:.5f}  v3 {train_ll['v3']:.5f}  ({time.time() - t0:.0f}s)", flush=True)

    pred3, snaps = run(D, perf, p3, table, eval_ms, until=TEST, snap_season=TEST, t2=t2, picks=picks)
    predb, _ = run(D, perf, pb, table, eval_ms, until=TEST)
    pin = json.loads(PIN.read_text()) if PIN.exists() else {}
    res = score_2026({"v3": pred3, "b": predb}, eval_ms, pin)

    teams = sorted({t for s in snaps for t in s["teams"]})
    matches = []
    for m in D["matches"]:
        if m["season"] == TEST and m["match_id"] in pred3:
            em = eval_ms[m["match_id"]]
            matches.append({"id": m["match_id"], "day": math.floor(m["t"]), "a": m["a"], "b": m["b"],
                            "event": meta["events"].get(m["event_id"], {}).get("name"),
                            "y": em["y"], "score": [sum(1 for _, w in em["maps"] if w),
                                                    sum(1 for _, w in em["maps"] if not w)],
                            "p_v3": pred3[m["match_id"]]["series"], "p_b": predb[m["match_id"]]["series"]})
    out = {"label": "Team-strength timeline 2026; tuned on 2024-25 only (2023 burn-in); 2026 untouched by tuning",
           "params_b": asdict(pb), "params_v3": asdict(p3), "train_map_ll_2024_25": train_ll,
           "score_2026": res, "epoch": "2020-01-01",
           "teams": {t: meta["teams"][t] for t in teams}, "snapshots": snaps, "matches": matches,
           "tuning_log_tail": log[-8:], "runtime_s": time.time() - t0}
    Path(a.out).write_text(json.dumps(out, default=float))
    print(json.dumps({k: res[k] for k in ("n_matches", "n_events", "v3", "b", "v3_minus_b")}, default=float, indent=0))
    print(json.dumps(res["with_pinnacle"], default=float, indent=0))
    print(asdict(p3))


if __name__ == "__main__":
    main()
