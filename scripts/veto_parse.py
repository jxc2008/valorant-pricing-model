"""Parse vlr veto text into ordered ban/pick steps (research; feeds the veto model and the pick test).

vlr format:  "DRG ban Haven; JDG ban Pearl; DRG pick Abyss; JDG pick Breeze; DRG ban Split; JDG ban Bind;
              Corrode remains"   (BO5: ban, ban, pick x4, remains)
Junk prefixes ("Map Veto & VOD Unavaliable", stray numbers) are skipped. Team tags resolve to the match's
two team ids by tag (case-insensitive); if exactly one tag matches, the other tag is the other team.

parse_veto(text, tags) -> Veto | None, where tags = {team_id: tag}. ``ok`` is True when the sequence has
the expected shape for the format (BO3: 2 picks + 1 decider; BO5: 4 picks + 1 decider; BO1: decider).

Usage (validation against map_results.picked_by_id):
  python scripts/veto_parse.py --db ../thunderedge/data/valorant_stats.db
"""
from __future__ import annotations

import argparse
import re
import sqlite3
from collections import Counter
from dataclasses import dataclass, field

STEP = re.compile(r"^(?P<tag>.+?)\s+(?P<act>ban|pick)\s+(?P<map>[A-Za-z]+)$")
REMAINS = re.compile(r"^(?P<map>[A-Za-z]+)\s+remains$")


@dataclass
class Veto:
    steps: list[tuple[int, str, str]] = field(default_factory=list)  # (team_id, 'ban'|'pick', map)
    decider: str | None = None
    unresolved: int = 0

    def picks(self) -> list[tuple[int, str]]:
        return [(t, m) for t, a, m in self.steps if a == "pick"]

    def shape_ok(self, best_of: int) -> bool:
        need = {1: 0, 3: 2, 5: 4}.get(best_of)
        return need is not None and len(self.picks()) == need and self.decider is not None and self.unresolved == 0

    def played(self) -> list[str]:
        return [m for _, m in self.picks()] + ([self.decider] if self.decider else [])


def parse_veto(text: str, tags: dict[int, str]) -> Veto | None:
    if not text:
        return None
    raw: list[tuple[str, str, str]] = []
    v = Veto()
    for part in (x.strip() for x in text.split(";")):
        if not part:
            continue
        m = STEP.match(part)
        if m:
            raw.append((m["tag"].strip(), m["act"], m["map"]))
            continue
        r = REMAINS.match(part)
        if r and v.decider is None:
            v.decider = r["map"]
    if not raw:
        return None
    low = {tid: (tg or "").lower() for tid, tg in tags.items()}
    seen = {t for t, _, _ in raw}
    resolve: dict[str, int] = {}
    for t in seen:
        hit = [tid for tid, tg in low.items() if tg and tg == t.lower()]
        if len(hit) == 1:
            resolve[t] = hit[0]
    left = [t for t in seen if t not in resolve]
    free = [tid for tid in tags if tid not in resolve.values()]
    if len(left) == 1 and len(free) == 1:
        resolve[left[0]] = free[0]
    for t, act, mp in raw:
        if t in resolve:
            v.steps.append((resolve[t], act, mp))
        else:
            v.unresolved += 1
    return v


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    a = ap.parse_args()
    con = sqlite3.connect(a.db)
    tag = dict(con.execute("SELECT team_id, tag FROM teams"))
    picked = {(mid, name): pb for mid, name, pb in con.execute(
        "SELECT match_id, map_name, picked_by_id FROM map_results")}
    stats: Counter = Counter()
    for mid, bo, text, t1, t2 in con.execute(
            "SELECT match_id, best_of, veto_text, team1_id, team2_id FROM research_matches"):
        v = parse_veto(text or "", {t1: tag.get(t1), t2: tag.get(t2)})
        stats["matches"] += 1
        if v is None:
            stats["no_veto"] += 1
            continue
        stats["shape_ok" if v.shape_ok(bo) else "shape_bad"] += 1
        for t, m in v.picks():
            pb = picked.get((mid, m))
            if pb is None:
                stats["pick_not_in_map_results"] += 1
            else:
                stats["pick_agree" if pb == t else "pick_disagree"] += 1
    print(dict(stats))


if __name__ == "__main__":
    main()
