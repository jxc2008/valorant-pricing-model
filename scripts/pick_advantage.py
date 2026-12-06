"""Map-pick advantage test (PRICING_SPEC section 4). Research only.

Question: does the team that picked a map win it more often than its pre-match strength predicts?

For every map with a known picker (map_results.picked_by_id), take the model's pre-match P(picker wins
that map) with NO pick term (walk-forward engine state before the match; v3 params, tuned on 2024-25),
and compare with the result. Reported for 2024-25 (the seasons a pick term would be tuned on) and, once,
for 2026:
  raw picker win rate; mean model P(picker); excess = mean(won - P);
  pi = fitted offset in logit(P(picker wins)) = logit(p_model) + pi (one-parameter logistic, map-logit units);
  excess by model P(picker) bucket (< 0.45, 0.45-0.55, > 0.55);
  the same with the team x map term switched off (v0_teammap = 0), to see how much of a raw pick edge the
  team x map offsets already absorb.
95% CIs: bootstrap clustered by event. Decision rule (fixed in advance): add a global pick bonus to the
engine only if the 2024-25 excess CI for the v3 model excludes 0.

Usage: python scripts/pick_advantage.py --db ../thunderedge/data/valorant_stats.db \
          --out ../thunderedge/research/out/pick_advantage.json
"""
from __future__ import annotations

import argparse
import json
import math
import sqlite3
import sys
from dataclasses import replace
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from scripts.rating_eval import boot, load  # noqa: E402
from scripts.strength_timeline import load_perf, run  # noqa: E402
from scripts.walkforward_eval import load_matches  # noqa: E402
from src.rating.dp_table import MapTable  # noqa: E402
from src.rating.engine import EngineParams  # noqa: E402

BUCKETS = ((0.0, 0.45, "picker P < 0.45"), (0.45, 0.55, "0.45-0.55"), (0.55, 1.01, "picker P > 0.55"))


def lg(p: float) -> float:
    p = min(max(p, 1e-6), 1 - 1e-6)
    return math.log(p / (1 - p))


def fit_offset(rows: list[dict]) -> float:
    """MLE of pi in logit P = logit(p) + pi (Newton)."""
    x = np.array([lg(r["p"]) for r in rows])
    y = np.array([r["y"] for r in rows], float)
    pi = 0.0
    for _ in range(30):
        q = 1 / (1 + np.exp(-(x + pi)))
        g, h = float(np.sum(y - q)), float(np.sum(q * (1 - q)))
        if h <= 0:
            break
        pi += g / h
    return pi


def rows_for(pred: dict, eval_ms: dict, picked: dict, seasons) -> list[dict]:
    out = []
    for mid, o in pred.items():
        em = eval_ms[mid]
        if em["season"] not in seasons:
            continue
        for name, a_won in em["maps"]:
            pb = picked.get((mid, name))
            if pb not in (em["a"], em["b"]) or name not in o["maps"]:
                continue
            pa = o["maps"][name]
            is_a = pb == em["a"]
            out.append({"event_id": em["event_id"], "p": pa if is_a else 1 - pa,
                        "y": int(a_won) if is_a else 1 - int(a_won)})
    return out


def summarize(rows: list[dict]) -> dict:
    def mean_key(k):
        return lambda rs: float(np.mean([r[k] for r in rs]))

    def excess(rs):
        return float(np.mean([r["y"] - r["p"] for r in rs]))

    res = {"n_maps": len(rows), "n_events": len({r["event_id"] for r in rows}),
           "picker_win_rate": boot(mean_key("y"), rows), "mean_model_p": boot(mean_key("p"), rows),
           "excess": boot(excess, rows), "pi_map_logit": boot(fit_offset, rows), "by_bucket": {}}
    for lo, hi, lab in BUCKETS:
        b = [r for r in rows if lo <= r["p"] < hi]
        res["by_bucket"][lab] = {"n": len(b), "excess": boot(excess, b) if len(b) >= 5 else {"n": len(b)},
                                 "win_rate": float(np.mean([r["y"] for r in b])) if b else None,
                                 "mean_p": float(np.mean([r["p"] for r in b])) if b else None}
    return res


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    out_dir = Path(a.out).parent
    D, perf, ms = load(a.db), load_perf(a.db), load_matches(a.db)
    eval_ms = {m["match_id"]: m for m in ms}
    for m in D["matches"]:
        if m["match_id"] in eval_ms:
            eval_ms[m["match_id"]].update(event_id=m["event_id"], t=m["t"])
    con = sqlite3.connect(a.db)
    picked = {(mid, name): pb for mid, name, pb in con.execute(
        "SELECT match_id, map_name, picked_by_id FROM map_results WHERE picked_by_id IS NOT NULL")}
    table = MapTable()
    v3 = EngineParams(**json.loads((out_dir / "strength_timeline.tuning.json").read_text())["p3"])
    models = {"v3": v3, "v3_no_teammap": replace(v3, v0_teammap=0.0)}
    res: dict = {"label": "Map-pick advantage; model P has no pick term; v3 tuned on 2024-25", "params_v3": v3.__dict__}
    for k, p in models.items():
        pred = run(D, perf, p, table, eval_ms, until=2026)[0]
        res[k] = {"train_2024_25": summarize(rows_for(pred, eval_ms, picked, (2024, 2025))),
                  "test_2026": summarize(rows_for(pred, eval_ms, picked, (2026,)))}
    ex = res["v3"]["train_2024_25"]["excess"]
    res["decision"] = {"add_pick_bonus": bool(ex["lo"] > 0 or ex["hi"] < 0),
                       "rule": "add a global pick bonus only if the 2024-25 excess CI (v3) excludes 0"}
    Path(a.out).write_text(json.dumps(res, indent=1, default=float))
    for k in models:
        for split in ("train_2024_25", "test_2026"):
            r = res[k][split]

            def f(x):
                return f"{x['est']:+.4f} [{x['lo']:+.4f}, {x['hi']:+.4f}]"
            print(f"{k:14s} {split:14s} n={r['n_maps']:4d} ev={r['n_events']:3d} win {r['picker_win_rate']['est']:.3f} "
                  f"P {r['mean_model_p']['est']:.3f} excess {f(r['excess'])} pi {f(r['pi_map_logit'])}")
            for lab, b in r["by_bucket"].items():
                e = b["excess"]
                print(f"    {lab:16s} n={b['n']:4d} " + (f(e) if "est" in e else ""))
    print(res["decision"])


if __name__ == "__main__":
    main()
