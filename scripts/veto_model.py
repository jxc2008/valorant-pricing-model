"""Veto model: fit on 2024-25 vetoes, then price 2026 matches before the veto (research only).

Walk-forward over all tier-1 matches (2023 = burn-in for ratings and veto history). For every match with a
well-formed parsed veto (BO3/BO5, 7-map pool):
  - pre-match: P(A wins m) for every pool map from the v3 rating engine (no pick bonus), the teams' veto
    history features, and each actual ban/pick decision with its options;
  - then the veto history and the ratings are updated with the match.
The conditional-logit weights (src/rating/veto.py) are fitted on 2024-25 decisions only.

2026 (never used for fitting), with event-clustered 95% CIs:
  decision log loss per action vs uniform-over-remaining and vs history-only / strength-only fits;
  P(actual set of played maps) and top-choice accuracy for picks;
  series log loss before the veto: veto model vs the current shadow approach (mean map probability over
  the pool, composed as a series) vs after the veto (actual maps; the earlier evaluations' setting);
  map-position markets (map 1 / map 2 / map 3) before the veto: veto model with the per-map pick bonus
  vs the pool mean.
"First actor" (who bans first) is taken from the veto text; it is set by seeding before the veto.

Usage: python scripts/veto_model.py --db ../thunderedge/data/valorant_stats.db \
          --out ../thunderedge/research/out/veto_model.json
"""
from __future__ import annotations

import argparse
import json
import math
import sqlite3
import sys
from dataclasses import asdict
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from scripts.rating_eval import boot, load  # noqa: E402
from scripts.strength_timeline import load_perf  # noqa: E402
from scripts.veto_parse import parse_veto  # noqa: E402
from scripts.walkforward_eval import ll, load_matches, series_p  # noqa: E402
from src.rating.dp_table import MapTable  # noqa: E402
from src.rating.engine import Engine, EngineParams, Team  # noqa: E402
from src.rating.prematch import MAP_PICK_BONUS  # noqa: E402
from src.rating.veto import (  # noqa: E402
    ORDER,
    History,
    VetoParams,
    features,
    fit,
    mean_ll,
    sequence_dist,
    shares,
)

TRAIN, TEST = (2024, 2025), 2026


def lgt(p: float) -> float:
    p = min(max(p, 1e-6), 1 - 1e-6)
    return math.log(p / (1 - p))


def walk(D: dict, perf: dict, params: EngineParams, table: MapTable, eval_ms: dict, vetoes: dict) -> list[dict]:
    eng, hist, out = Engine(params), History(), []
    for m in D["matches"]:
        a, b = m["a"], m["b"]
        ra, rb = D["region"].get(a), D["region"].get(b)
        if ra is None or rb is None or not m["games"]:
            continue
        g0 = m["games"][0][0]
        fa, fb = D["fives"].get((g0, a)), D["fives"].get((g0, b))
        v, em = vetoes.get(m["match_id"]), eval_ms.get(m["match_id"])
        if v is not None and em is not None and fa and fb:
            pool = tuple(sorted({mp for _, _, mp in v.steps} | {v.decider}))
            first = v.steps[0][0]
            second = b if first == a else a
            A, B = Team(a, fa, ra), Team(b, fb, rb)
            pa = {}
            for mp in pool:
                d, dv, dl, _ = eng.predict_map(A, B, mp, m["t"], m["season"])
                pa[mp] = table.map_p(d, dv, dl)
                pb = table.map_p(d + MAP_PICK_BONUS, dv, dl), table.map_p(d - MAP_PICK_BONUS, dv, dl)
                pa[(mp, "a_pick")], pa[(mp, "b_pick")] = pb
            adv = {}
            for mp in pool:
                adv[(a, mp)], adv[(b, mp)] = lgt(pa[mp]), -lgt(pa[mp])
            sh = shares(hist, (a, b), pool, m["t"])
            remaining = list(pool)
            decisions = []
            for team, act, mp in v.steps:
                if mp not in remaining:
                    break
                opp = b if team == a else a
                X = [features(act, team, opp, r, adv, sh) for r in remaining]
                decisions.append((act, X, remaining.index(mp), len(remaining)))
                remaining.remove(mp)
            out.append({"match_id": m["match_id"], "season": m["season"], "event_id": m["event_id"],
                        "best_of": em["best_of"], "a": a, "b": b, "first": first, "second": second,
                        "pool": pool, "pa": pa, "adv": adv, "sh": sh, "decisions": decisions,
                        "played": v.played(), "picks": v.picks(), "y": em["y"], "maps": em["maps"]})
            hist.add(v.steps, m["t"])
        for g, mp, (k1, n1, k2, n2) in m["games"]:
            f1, f2 = D["fives"].get((g, a)), D["fives"].get((g, b))
            if f1 and f2 and n1 + n2 > 0:
                eng.update_map(Team(a, f1, ra), Team(b, f2, rb), mp, m["t"], m["season"], (k1, n1), (k2, n2),
                               perf.get(g))
    return out


def decisions_of(rows: list[dict], act: str, cols: tuple[int, ...] = (0, 1, 2)) -> list:
    return [(act, [x[list(cols)] for x in X], c) for r in rows for a_, X, c, _ in r["decisions"] if a_ == act]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    out_dir = Path(a.out).parent
    D, perf, ms = load(a.db), load_perf(a.db), load_matches(a.db)
    eval_ms = {m["match_id"]: m for m in ms}
    con = sqlite3.connect(a.db)
    tag = dict(con.execute("SELECT team_id, tag FROM teams"))
    vetoes = {}
    for mid, bo, text, t1, t2 in con.execute(
            "SELECT match_id, best_of, veto_text, team1_id, team2_id FROM research_matches"):
        v = parse_veto(text or "", {t1: tag.get(t1), t2: tag.get(t2)})
        if v is not None and bo in ORDER and v.shape_ok(bo) and len(v.steps) == len(ORDER[bo]) \
                and len({mp for _, _, mp in v.steps} | {v.decider}) == 7 \
                and tuple(x for _, x, _ in v.steps) == ORDER[bo] \
                and all(v.steps[i][0] == v.steps[i % 2][0] for i in range(len(v.steps))) \
                and v.steps[0][0] != v.steps[1][0]:
            vetoes[mid] = v
    v3 = EngineParams(**json.loads((out_dir / "strength_timeline.tuning.json").read_text())["p3"])
    rows = walk(D, perf, v3, MapTable(), eval_ms, vetoes)
    tr = [r for r in rows if r["season"] in TRAIN]
    te = [r for r in rows if r["season"] == TEST]
    print(f"{len(vetoes)} clean vetoes; rows {len(rows)} (train {len(tr)}, 2026 {len(te)})", flush=True)

    # ---- fit (2024-25 only)
    fits = {}
    for act in ("ban", "pick"):
        w_full, _ = fit(decisions_of(tr, act))
        w_hist, _ = fit(decisions_of(tr, act, (1, 2)))
        w_adv, _ = fit(decisions_of(tr, act, (0,)))
        fits[act] = {"full": w_full, "hist_only": w_hist, "adv_only": w_adv}
    vp = VetoParams(ban=tuple(fits["ban"]["full"]), pick=tuple(fits["pick"]["full"]))

    res: dict = {"label": "Veto model; fitted on 2024-25 decisions; 2026 reported once",
                 "n_clean_vetoes": len(vetoes), "n_train_matches": len(tr), "n_test_matches": len(te),
                 "weights": {"ban [-adv, own ban share, opp pick share]": list(vp.ban),
                             "pick [adv, own pick share, opp ban share]": list(vp.pick)},
                 "map_pick_bonus": MAP_PICK_BONUS}

    # ---- decision log loss
    dec: dict = {}
    for split, rs in (("train_2024_25", tr), ("test_2026", te)):
        dec[split] = {}
        for act in ("ban", "pick"):
            full, hist_d, adv_d = decisions_of(rs, act), decisions_of(rs, act, (1, 2)), decisions_of(rs, act, (0,))
            uni = float(np.mean([math.log(n) for r in rs for a_, _, _, n in r["decisions"] if a_ == act]))
            dec[split][act] = {"n": len(full), "uniform": uni, "full": mean_ll(full, fits[act]["full"]),
                               "history_only": mean_ll(hist_d, fits[act]["hist_only"]),
                               "strength_only": mean_ll(adv_d, fits[act]["adv_only"])}
    res["decision_log_loss"] = dec

    # ---- pricing before the veto (2025 for reference, 2026 test)
    def price_rows(rs: list[dict]) -> list[dict]:
        out = []
        for r in rs:
            bo, pa = r["best_of"], r["pa"]
            dist = sequence_dist(bo, r["first"], r["second"], r["pool"], r["adv"], r["sh"], vp)
            p_veto = sum(p * series_p([pa[m] for m in seq], bo) for seq, p in dist.items())
            pbar = float(np.mean([pa[m] for m in r["pool"]]))
            p_pool = series_p([pbar] * bo, bo)
            p_post = series_p([pa[m] for m in r["played"]], bo)
            played_set = frozenset(r["played"])
            p_set = sum(p for seq, p in dist.items() if frozenset(seq) == played_set)
            # map-position markets: map k = k-th pick (first actor's picks on odd k), last = decider
            pos = []
            order_teams = [r["first"], r["second"]] * 2
            res_by_map = dict(r["maps"])
            for k in range(bo):
                if k >= len(r["played"]) or r["played"][k] not in res_by_map:
                    continue
                mk = r["played"][k]
                y = res_by_map[mk]
                pv = 0.0
                for seq, p in dist.items():
                    m_ = seq[k]
                    if k < bo - 1:
                        picker = order_teams[k]
                        pv += p * pa[(m_, "a_pick" if picker == r["a"] else "b_pick")]
                    else:
                        pv += p * pa[m_]
                pos.append((k, pv, pbar, y))
            out.append({"event_id": r["event_id"], "y": r["y"], "veto": p_veto, "pool": p_pool, "post": p_post,
                        "p_set": p_set, "pos": pos})
        return out

    def sll(k):
        return lambda rs: float(np.mean([ll(np.array([x[k]]), np.array([x["y"]]))[0] for x in rs]))

    def pos_ll(i):
        return lambda rs: float(np.mean([ll(np.array([p[i]]), np.array([p[3]]))[0] for x in rs for p in x["pos"]]))

    pricing = {}
    for split, rs in (("2025_in_sample", [r for r in tr if r["season"] == 2025]), ("test_2026", te)):
        pr = price_rows(rs)
        pricing[split] = {
            "n_matches": len(pr), "n_events": len({x["event_id"] for x in pr}),
            "series_ll": {k: boot(sll(k), pr) for k in ("veto", "pool", "post")},
            "veto_minus_pool": boot(lambda x: sll("veto")(x) - sll("pool")(x), pr),
            "veto_minus_post": boot(lambda x: sll("veto")(x) - sll("post")(x), pr),
            "mean_p_actual_map_set": float(np.mean([x["p_set"] for x in pr])),
            "map_position": {"n_maps": sum(len(x["pos"]) for x in pr),
                             "veto_with_pick_bonus": boot(pos_ll(1), pr), "pool_mean": boot(pos_ll(2), pr),
                             "diff": boot(lambda x: pos_ll(1)(x) - pos_ll(2)(x), pr)}}
    res["pricing"] = pricing
    Path(a.out).write_text(json.dumps(res, indent=1, default=float))
    print(json.dumps(res["weights"]))
    for split, d in dec.items():
        for act, v in d.items():
            print(split, act, v["n"], {k: round(x, 4) for k, x in v.items() if k != "n"})
    for split, p in pricing.items():
        f = {k: round(v["est"], 4) for k, v in p["series_ll"].items()}
        dvp = p["veto_minus_pool"]
        mp = p["map_position"]
        print(split, p["n_matches"], f, "veto-pool", round(dvp["est"], 4), [round(dvp["lo"], 4), round(dvp["hi"], 4)],
              "P(set)", round(p["mean_p_actual_map_set"], 3), "| maps", mp["n_maps"],
              round(mp["veto_with_pick_bonus"]["est"], 4), round(mp["pool_mean"]["est"], 4),
              [round(mp["diff"][q], 4) for q in ("est", "lo", "hi")])
    print(asdict(vp))


if __name__ == "__main__":
    main()
