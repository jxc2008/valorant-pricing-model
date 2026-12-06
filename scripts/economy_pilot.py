"""Economy pilot analysis (research only): does knowing each round's buy state improve the ratings?

Data: thunderedge research/cache/economy_pilot.json (vlr economy tab, 200 matches of 2025 Stage 2 + EWC 2025,
Jul-Aug 2025; gitignored). Regulation rounds 1-24. vlr buy classes: bp = pistol, b1 = eco (< 5k loadout),
b2 = semi, b3 = full.

1. Descriptive: round win rate of team 1 by buy matchup (event-clustered CIs), incl. the gun-vs-eco rate
   against the production constant GUN_WIN_RATE = 0.822.
2. Predictive (no tuning; variants fixed in advance): the v3 engine is run with the pilot maps' half
   counts rebuilt from a subset of rounds; every other map is unchanged.
     raw       all regulation rounds (= v3)
     no_eco    drop rounds where exactly one team is on an eco (b1) buy
     gun_only  keep only pistols and rounds where both teams are on the same buy class
   Scored on tier-1 maps/series played from the second pilot week to the end of 2025 (their pre-match
   ratings can include pilot maps), with paired differences vs raw.

Usage: python scripts/economy_pilot.py --db ../thunderedge/data/valorant_stats.db \
          --econ ../thunderedge/research/cache/economy_pilot.json --out ../thunderedge/research/out/economy_pilot.json
"""
from __future__ import annotations

import argparse
import copy
import json
import sys
from collections import defaultdict
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from scripts.rating_eval import boot, load  # noqa: E402
from scripts.strength_timeline import load_perf, run  # noqa: E402
from scripts.walkforward_eval import ll, load_matches  # noqa: E402
from src.rating.dp_table import MapTable  # noqa: E402
from src.rating.engine import EngineParams  # noqa: E402

GUN = ("b2", "b3")


def keep_round(r: dict, variant: str) -> bool:
    b1, b2 = r["t1_buy"], r["t2_buy"]
    if variant == "raw":
        return True
    if variant == "no_eco":
        return not ((b1 == "b1") ^ (b2 == "b1"))
    if variant == "gun_only":
        return b1 == b2
    raise ValueError(variant)


def half_counts(rounds: list[dict], variant: str) -> tuple[int, int, int, int]:
    """(team1 rounds won attacking, team1 attack rounds, won defending, defence rounds), kept rounds only."""
    k1 = n1 = k2 = n2 = 0
    for r in rounds:
        if r["round"] > 24 or r.get("win_side") not in ("atk", "def") or not keep_round(r, variant):
            continue
        t1_won = r["winner"] == 1
        t1_atk = (r["win_side"] == "atk") == t1_won
        if t1_atk:
            n1 += 1
            k1 += int(t1_won)
        else:
            n2 += 1
            k2 += int(t1_won)
    return k1, n1, k2, n2


def descriptive(econ: dict, event_of: dict) -> dict:
    rows = []
    for mid, games in econ.items():
        for rs in games.values():
            for r in rs:
                if r["round"] <= 24:
                    rows.append({"event_id": event_of.get(int(mid)), "b1": r["t1_buy"], "b2": r["t2_buy"],
                                 "w": int(r["winner"] == 1)})
    out = {"n_rounds": len(rows)}
    labels = {"b3": "full", "b2": "semi", "b1": "eco", "bp": "pistol"}
    groups = defaultdict(list)
    for r in rows:
        a, b = r["b1"], r["b2"]
        if a == b:
            continue
        # orient as (better buy, worse buy): buy order eco < semi < full
        rank = {"b1": 0, "b2": 1, "b3": 2}
        if a in rank and b in rank:
            hi, lo = (a, b) if rank[a] > rank[b] else (b, a)
            groups[f"{labels[hi]} vs {labels[lo]}"].append({**r, "y": r["w"] if a == hi else 1 - r["w"]})
    for k, g in groups.items():
        out[k] = boot(lambda rs: float(np.mean([x["y"] for x in rs])), g)
    gun_vs_eco = groups.get("full vs eco", []) + groups.get("semi vs eco", [])
    out["gun (semi/full) vs eco"] = boot(lambda rs: float(np.mean([x["y"] for x in rs])), gun_vs_eco)
    out["GUN_WIN_RATE_constant"] = 0.822
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    ap.add_argument("--econ", required=True)
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    out_dir = Path(a.out).parent
    econ = json.loads(Path(a.econ).read_text())
    D, perf, ms = load(a.db), load_perf(a.db), load_matches(a.db)
    eval_ms = {m["match_id"]: m for m in ms}
    for m in D["matches"]:
        if m["match_id"] in eval_ms:
            eval_ms[m["match_id"]].update(event_id=m["event_id"], t=m["t"])
    event_of = {m["match_id"]: m["event_id"] for m in D["matches"]}
    pilot_t = [m["t"] for m in D["matches"] if str(m["match_id"]) in econ]
    t_start = min(pilot_t) + 7
    v3 = EngineParams(**json.loads((out_dir / "strength_timeline.tuning.json").read_text())["p3"])
    table = MapTable()
    res: dict = {"label": "Economy pilot (2025 Stage 2 + EWC 2025, 200 matches); no tuning",
                 "n_pilot_matches": len(econ), "n_pilot_maps": sum(len(v) for v in econ.values()),
                 "descriptive": descriptive(econ, event_of)}
    preds = {}
    for variant in ("raw", "no_eco", "gun_only"):
        Dv = copy.copy(D)
        Dv["matches"] = []
        changed = 0
        for m in D["matches"]:
            games = econ.get(str(m["match_id"]))
            if games:
                m = {**m, "games": [(g, mp, half_counts(games[str(g)], variant) if str(g) in games else cnt)
                                    for g, mp, cnt in m["games"]]}
                changed += sum(1 for g, _, _ in m["games"] if str(g) in games)
            Dv["matches"].append(m)
        preds[variant] = run(Dv, perf, v3, table, eval_ms, until=2025)[0]
        res[f"maps_rebuilt_{variant}"] = changed
    # sanity: raw rebuild equals stored counts on non-OT maps -> raw predictions ~ v3
    rows = []
    for mid, em in eval_ms.items():
        if em["season"] != 2025 or not (t_start <= em["t"]) or any(mid not in p for p in preds.values()):
            continue
        rows.append({"event_id": em["event_id"], "y": em["y"], "maps": em["maps"], **{k: preds[k][mid] for k in preds}})

    def sll(k):
        return lambda rs: float(np.mean([ll(np.array([r[k]["series"]]), np.array([r["y"]]))[0] for r in rs]))

    def mll(k):
        return lambda rs: float(np.mean([ll(np.array([r[k]["maps"][n]]), np.array([y]))[0]
                                         for r in rs for n, y in r["maps"] if n in r[k]["maps"]]))

    ev = {"window": "second pilot week to end of 2025", "n": len(rows), "n_events": len({r["event_id"] for r in rows})}
    for k in preds:
        ev[k] = {"series_ll": boot(sll(k), rows), "map_ll": boot(mll(k), rows)}
        if k != "raw":
            ev[k]["series_minus_raw"] = boot(lambda x, k=k: sll(k)(x) - sll("raw")(x), rows)
            ev[k]["map_minus_raw"] = boot(lambda x, k=k: mll(k)(x) - mll("raw")(x), rows)
    res["predictive"] = ev
    Path(a.out).write_text(json.dumps(res, indent=1, default=float))
    d = res["descriptive"]
    print("rounds", d["n_rounds"], {k: (round(v["est"], 3), round(v["lo"], 3), round(v["hi"], 3), v["n"])
                                    for k, v in d.items() if isinstance(v, dict) and "est" in v})
    print("eval", ev["n"], ev["n_events"])
    for k in preds:
        e = ev[k]
        extra = "" if k == "raw" else (f" series {e['series_minus_raw']['est']:+.4f} [{e['series_minus_raw']['lo']:+.4f}, "
                                       f"{e['series_minus_raw']['hi']:+.4f}] map {e['map_minus_raw']['est']:+.4f} "
                                       f"[{e['map_minus_raw']['lo']:+.4f}, {e['map_minus_raw']['hi']:+.4f}]")
        print(k, round(e["series_ll"]["est"], 4), round(e["map_ll"]["est"], 4), extra)


if __name__ == "__main__":
    main()
