"""Are the four rebuilt-roster fixes necessary? Tune on 2024-25 only, report 2026 once.

Fixes (src/rating/engine.py, all off in the current v3 = strength_timeline.tuning.json):
  newcomer  newcomer_mu, w_newplayer, w_t2 (tier-2 signal, research/out/t2_player_priors.json)
  shrink    season_shrink
  rebuild   rebuild_pen, rebuild_days
  early     early_boost, early_maps

Procedure (fixed before looking at 2026):
  1. each fix alone: coordinate descent (2 passes) over its own grid from v3, on 2024-25 map log loss;
  2. all four jointly: same, over the union grid;
  3. leave-one-out from the joint fit: reset one fix to v3's values;
  4. keep rule: a fix stays only if removing it from the joint fit worsens map log loss in 2024 AND in
     2025 separately (both training seasons must agree); dropped fixes are reset and the rest re-tuned.
2026 (never used above): series / map log loss with event-clustered 95% CIs, the change vs v3, and two
pre-declared slices: matches of "rebuilt" teams (>= 2 of the first 2026 five not in the team's last 2025
five, or no 2025 five) in their first 60 days of 2026; and every other 2026 match.

Usage: python scripts/rebuild_fixes.py --db ../thunderedge/data/valorant_stats.db \
          --out ../thunderedge/research/out/rebuild_fixes.json [--set side --out .../side_offset.json]
"""
from __future__ import annotations

import argparse
import json
import time
from dataclasses import asdict, replace
from pathlib import Path

import numpy as np

import sys
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from scripts.rating_eval import boot, load  # noqa: E402
from scripts.strength_timeline import load_perf, load_picks, load_t2, map_ll, run  # noqa: E402
from scripts.walkforward_eval import ll, load_matches  # noqa: E402
from src.rating.dp_table import MapTable  # noqa: E402
from src.rating.engine import EngineParams  # noqa: E402

FIXES = {
    "newcomer": {"newcomer_mu": [-0.3, -0.2, -0.1, 0.0, 0.1], "w_newplayer": [0.0, 0.25, 0.5, 0.8],
                 "w_t2": [0.0, 0.5, 1.0]},
    "shrink": {"season_shrink": [0.0, 0.1, 0.25, 0.5]},
    "rebuild": {"rebuild_pen": [0.0, 0.05, 0.1, 0.2, 0.4], "rebuild_days": [60.0, 120.0, 240.0]},
    "early": {"early_boost": [0.0, 0.5, 1.0, 2.0, 4.0], "early_maps": [5, 10, 20]},
}
SETS = {
    "rebuild": FIXES,
    # team attack/defence lean (engine v0_side / q_side); single fix, same procedure and keep rule
    "side": {"side": {"v0_side": [0.0, 0.002, 0.005, 0.01, 0.02, 0.05], "q_side": [0.0, 1e-5, 5e-5, 2e-4]}},
    # global map-pick bonus (round-logit units), added after the pick test (pick_advantage.json)
    "pick": {"pick": {"pick_bonus": [0.0, 0.005, 0.01, 0.02, 0.03, 0.05, 0.08]}},
}
TRAIN, TEST = (2024, 2025), 2026


def descent(score, base: EngineParams, grid: dict, label: str, passes: int = 2) -> tuple[EngineParams, float]:
    best, best_s = base, score(base)
    for _ in range(passes):
        improved = False
        for k, vals in grid.items():
            for v in vals:
                if getattr(best, k) == v:
                    continue
                s = score(cand := replace(best, **{k: v}))
                if s < best_s - 1e-7:
                    best, best_s, improved = cand, s, True
        print(f"[{label}] {best_s:.5f} {({k: getattr(best, k) for k in grid})}", flush=True)
        if not improved:
            break
    return best, best_s


def rebuilt_teams(D: dict) -> dict[int, float]:
    """2026 team -> first 2026 day, for teams with >= 2 of their first 2026 five new (or no 2025 five)."""
    last25: dict = {}
    first26: dict = {}
    for m in D["matches"]:
        if not m["games"]:
            continue
        g0 = m["games"][0][0]
        for t in (m["a"], m["b"]):
            f = D["fives"].get((g0, t))
            if not f:
                continue
            if m["season"] == 2025:
                last25[t] = f
            elif m["season"] == 2026 and t not in first26:
                first26[t] = (f, m["t"])
    return {t: t0 for t, (f, t0) in first26.items() if t not in last25 or len(set(f) - set(last25[t])) >= 2}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--set", default="rebuild", choices=sorted(SETS),
                    help="which fix set to evaluate against v3 (default: the four rebuilt-roster fixes)")
    a = ap.parse_args()
    fixes = SETS[a.set]
    t0 = time.time()
    out_dir = Path(a.out).parent
    D, perf, ms = load(a.db), load_perf(a.db), load_matches(a.db)
    eval_ms = {m["match_id"]: m for m in ms}
    for m in D["matches"]:
        if m["match_id"] in eval_ms:
            eval_ms[m["match_id"]].update(event_id=m["event_id"], t=m["t"])
    table = MapTable()
    t2 = load_t2(out_dir / "t2_player_priors.json")
    picks = load_picks(a.db)
    v3 = EngineParams(**json.loads((out_dir / "strength_timeline.tuning.json").read_text())["p3"])

    cache: dict = {}

    def preds(p: EngineParams, until: int) -> dict:
        k = (json.dumps(asdict(p), sort_keys=True), until)
        if k not in cache:
            cache[k] = run(D, perf, p, table, eval_ms, until=until, t2=t2, picks=picks)[0]
        return cache[k]

    def score(p: EngineParams, seasons=TRAIN) -> float:
        return map_ll(preds(p, 2025), eval_ms, seasons)

    res: dict = {"label": "Rebuilt-roster fixes: tuned on 2024-25 only; 2026 reported once",
                 "v3": {"params": asdict(v3), "train": score(v3)}}
    print(f"v3 train {res['v3']['train']:.5f}  ({time.time() - t0:.0f}s)", flush=True)
    alone = {}
    for f, grid in fixes.items():
        p, s = descent(score, v3, grid, f"alone:{f}")
        alone[f] = p
        res[f"alone_{f}"] = {"params": {k: getattr(p, k) for k in grid}, "train": s}
    union = {k: v for g in fixes.values() for k, v in g.items()}
    joint, s_joint = descent(score, v3, union, "joint")
    res["joint"] = {"params": {k: getattr(joint, k) for k in union}, "train": s_joint,
                    "train_2024": score(joint, (2024,)), "train_2025": score(joint, (2025,))}
    keep = []
    for f, grid in fixes.items():
        p = replace(joint, **{k: getattr(v3, k) for k in grid})
        d24, d25 = score(p, (2024,)) - score(joint, (2024,)), score(p, (2025,)) - score(joint, (2025,))
        res[f"loo_{f}"] = {"train": score(p), "worse_2024": d24, "worse_2025": d25, "keep": d24 > 0 and d25 > 0}
        if d24 > 0 and d25 > 0:
            keep.append(f)
    final = replace(joint, **{k: getattr(v3, k) for f, g in fixes.items() if f not in keep for k in g})
    if set(keep) != set(fixes):
        final, _ = descent(score, final, {k: v for f in keep for k, v in fixes[f].items()}, "final")
    res["keep"] = keep
    res["final"] = {"params": asdict(final), "train": score(final)}
    print(f"keep {keep}  ({time.time() - t0:.0f}s)", flush=True)

    # ---- 2026, once
    models = {"v3": v3, **{f"alone_{f}": p for f, p in alone.items()}, "joint": joint, "final": final}
    P = {k: preds(p, TEST) for k, p in models.items()}
    reb = rebuilt_teams(D)
    rows = []
    for mid, em in eval_ms.items():
        if em["season"] != TEST or any(mid not in p for p in P.values()):
            continue
        early_reb = any(t in reb and em["t"] - reb[t] <= 60 for t in (em["a"], em["b"]))
        rows.append({"event_id": em["event_id"], "y": em["y"], "maps": em["maps"], "reb": early_reb,
                     **{k: P[k][mid] for k in P}})

    def sll(k):
        return lambda rs: float(np.mean([ll(np.array([r[k]["series"]]), np.array([r["y"]]))[0] for r in rs]))

    def mll(k):
        return lambda rs: float(np.mean([ll(np.array([r[k]["maps"][n]]), np.array([y]))[0]
                                         for r in rs for n, y in r["maps"] if n in r[k]["maps"]]))

    def diff(k, fn):
        return lambda rs: fn(k)(rs) - fn("v3")(rs)

    t26: dict = {"n": len(rows), "n_events": len({r["event_id"] for r in rows}), "n_rebuilt_teams": len(reb)}
    for name, sub in (("all", rows), ("rebuilt_first60d", [r for r in rows if r["reb"]]),
                      ("other", [r for r in rows if not r["reb"]])):
        t26[name] = {"n": len(sub), "n_events": len({r["event_id"] for r in sub})}
        for k in models:
            t26[name][k] = {"series_ll": boot(sll(k), sub), "map_ll": boot(mll(k), sub)}
            if k != "v3":
                t26[name][k]["series_minus_v3"] = boot(diff(k, sll), sub)
                t26[name][k]["map_minus_v3"] = boot(diff(k, mll), sub)
    res["test_2026"] = t26
    res["runtime_s"] = time.time() - t0
    Path(a.out).write_text(json.dumps(res, indent=1, default=float))
    Path(a.out).with_suffix(".final_params.json").write_text(json.dumps({"params": asdict(final)}))
    for name in ("all", "rebuilt_first60d", "other"):
        x = t26[name]
        print(name, x["n"])
        for k, v in x.items():
            if isinstance(v, dict) and "series_ll" in v:
                dd = v.get("series_minus_v3")
                print(f"  {k:16s} {v['series_ll']['est']:.4f}",
                      "" if dd is None else f"{dd['est']:+.4f} [{dd['lo']:+.4f}, {dd['hi']:+.4f}]")


if __name__ == "__main__":
    main()
