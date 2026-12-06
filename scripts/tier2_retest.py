"""Tier-2 re-test on outcomes with the v3 model (research only).

Arm v3     : tier-1 maps only (strength_timeline.tuning.json params).
Arm v3+T2  : the same engine also updated on every tier-2 (VCL 2025-26) map, with a tier offset (a team is
             tier 1 in a season if it played any tier-1 match that season, else tier 2). v0_tier is tuned
             on 2025 tier-1 map log loss (tier-2 data starts in 2025, so 2024 cannot inform it); all other
             parameters stay at v3.
Keep rule (fixed in advance): keep tier-2 only if the tuned arm improves 2025 tier-1 map log loss.
2026 (reported once): series and map log loss, paired difference with event-clustered 95% CIs, overall and
for matches with at least one player who debuted in tier 1 from tier 2 (t2_player_priors rows) in the
previous 120 days.

Usage: python scripts/tier2_retest.py --db ../thunderedge/data/valorant_stats.db \
          --t2-db ../thunderedge/data/valorant_tier2.db --out ../thunderedge/research/out/tier2_retest.json
"""
from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict, replace
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from scripts.rating_ablation import load_combined  # noqa: E402
from scripts.rating_eval import boot  # noqa: E402
from scripts.strength_timeline import load_perf, map_ll  # noqa: E402
from scripts.walkforward_eval import ll, load_matches, series_p  # noqa: E402
from src.rating.dp_table import MapTable  # noqa: E402
from src.rating.engine import Engine, EngineParams, Team  # noqa: E402

GRID_TIER = [0.02, 0.05, 0.1, 0.25, 0.5, 1.0]


def run(D: dict, perf: dict, params: EngineParams, table: MapTable, eval_ms: dict, until: int,
        use_t2: bool) -> dict:
    eng = Engine(params)
    pred: dict = {}

    def tier(team: int, season: int) -> int:
        return 1 if team in D["t1_by_season"].get(season, ()) else 2

    for m in D["matches"]:
        if m["season"] is None or m["season"] > until:
            continue
        if m.get("tier", 1) == 2 and not use_t2:
            continue
        a, b = m["a"], m["b"]
        ra, rb = D["region"].get(a), D["region"].get(b)
        if ra is None or rb is None or not m["games"]:
            continue
        g0 = m["games"][0][0]
        fa, fb = D["fives"].get((g0, a)), D["fives"].get((g0, b))
        em = eval_ms.get(m["match_id"]) if m.get("tier", 1) == 1 else None
        if em is not None and fa and fb:
            A, B = Team(a, fa, ra, tier(a, m["season"])), Team(b, fb, rb, tier(b, m["season"]))
            pm = {}
            for mp in em["pool"]:
                d, dv, dl, _ = eng.predict_map(A, B, mp, m["t"], m["season"])
                pm[mp] = table.map_p(d, dv, dl)
            pred[m["match_id"]] = {"series": series_p([pm[x] for x in em["pool"]], em["best_of"]), "maps": pm,
                                   "fives": fa + fb, "t": m["t"]}
        for g, mp, (k1, n1, k2, n2) in m["games"]:
            f1, f2 = D["fives"].get((g, a)), D["fives"].get((g, b))
            if f1 and f2 and n1 + n2 > 0:
                eng.update_map(Team(a, f1, ra, tier(a, m["season"])), Team(b, f2, rb, tier(b, m["season"])), mp,
                               m["t"], m["season"], (k1, n1), (k2, n2),
                               perf.get(g) if m.get("tier", 1) == 1 else None)
    return pred


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    ap.add_argument("--t2-db", required=True)
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    out_dir = Path(a.out).parent
    D = load_combined(a.db, a.t2_db)
    perf = load_perf(a.db)
    ms = load_matches(a.db)
    eval_ms = {m["match_id"]: m for m in ms}
    for m in D["matches"]:
        if m.get("tier", 1) == 1 and m["match_id"] in eval_ms:
            eval_ms[m["match_id"]].update(event_id=m["event_id"], t=m["t"])
    table = MapTable()
    v3 = EngineParams(**json.loads((out_dir / "strength_timeline.tuning.json").read_text())["p3"])
    base = run(D, perf, v3, table, eval_ms, 2025, use_t2=False)
    s_base = {s: map_ll(base, eval_ms, (s,)) for s in (2024, 2025)}
    tune = []
    for v in GRID_TIER:
        p = replace(v3, v0_tier=v)
        tune.append((v, map_ll(run(D, perf, p, table, eval_ms, 2025, use_t2=True), eval_ms, (2025,))))
        print("v0_tier", v, round(tune[-1][1], 5), flush=True)
    v_best, s_best = min(tune, key=lambda x: x[1])
    keep = s_best < s_base[2025]
    p_t2 = replace(v3, v0_tier=v_best)
    print(f"2025 map LL: v3 {s_base[2025]:.5f}  v3+T2 {s_best:.5f} (v0_tier {v_best})  keep={keep}", flush=True)

    # ---- 2026, once
    P = {"v3": run(D, perf, v3, table, eval_ms, 2026, use_t2=False),
         "v3_t2": run(D, perf, p_t2, table, eval_ms, 2026, use_t2=True)}
    debut = {}
    pri = out_dir / "t2_player_priors.json"
    if pri.exists():
        for r in json.loads(pri.read_text())["rows"]:
            debut[int(r["player_id"])] = int(r["first_t1_match_id"])
    first_t = {}
    for mid, o in P["v3"].items():
        for q in o["fives"]:
            if debut.get(q) == mid:
                first_t[q] = o["t"]
    rows = []
    for mid, em in eval_ms.items():
        if em["season"] != 2026 or any(mid not in p for p in P.values()):
            continue
        o = P["v3"][mid]
        recent = any(q in first_t and 0 <= o["t"] - first_t[q] <= 120 for q in o["fives"])
        rows.append({"event_id": em["event_id"], "y": em["y"], "maps": em["maps"], "debut120": recent,
                     **{k: P[k][mid] for k in P}})

    def sll(k):
        return lambda rs: float(np.mean([ll(np.array([r[k]["series"]]), np.array([r["y"]]))[0] for r in rs]))

    def mll(k):
        return lambda rs: float(np.mean([ll(np.array([r[k]["maps"][n]]), np.array([y]))[0]
                                         for r in rs for n, y in r["maps"] if n in r[k]["maps"]]))

    test = {}
    for name, sub in (("all", rows), ("with_t2_debutant_120d", [r for r in rows if r["debut120"]])):
        test[name] = {"n": len(sub), "n_events": len({r["event_id"] for r in sub}),
                      "series_ll": {k: boot(sll(k), sub) for k in P}, "map_ll": {k: boot(mll(k), sub) for k in P},
                      "series_t2_minus_v3": boot(lambda x: sll("v3_t2")(x) - sll("v3")(x), sub),
                      "map_t2_minus_v3": boot(lambda x: mll("v3_t2")(x) - mll("v3")(x), sub)}
    res = {"label": "Tier-2 re-test on outcomes, v3 model; v0_tier tuned on 2025; 2026 reported once",
           "n_t2_maps": D["n_t2_maps"], "train_map_ll": {"v3": s_base, "v3_t2_2025": s_best},
           "tuning": tune, "params_t2": asdict(p_t2), "keep_tier2": keep, "test_2026": test}
    Path(a.out).write_text(json.dumps(res, indent=1, default=float))
    for name, t in test.items():
        s, m_ = t["series_t2_minus_v3"], t["map_t2_minus_v3"]
        print(name, t["n"], "series", round(s["est"], 4), [round(s["lo"], 4), round(s["hi"], 4)],
              "map", round(m_["est"], 4), [round(m_["lo"], 4), round(m_["hi"], 4)])


if __name__ == "__main__":
    main()
