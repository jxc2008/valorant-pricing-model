"""Pre-match theo helpers for the research rating model (v3). NOT wired into live_theo or src/quoting.

Decisions recorded here (PRICING_SPEC, 2026-12-06):
  - Ratings: rating engine with the v3 parameters (scripts/strength_timeline.py tuning, 2024-25 only).
  - Map-pick bonus: +MAP_PICK_BONUS round-logit for the team that picked the map, applied to per-map
    quotes ONLY. Ratings are updated without it and series quotes do not use it (in a BO3 the two picks
    largely cancel; the bonus changed 2026 series log loss by +0.0001). Basis: pickers beat the model by
    +2.5 pts in 2024-25 [+0.7, +4.3] (n = 2,001 maps) and in 2026 [-0.5, +5.6] (n = 1,360);
    quote-time-only bonus: 2026 map log loss -0.0010 [-0.0031, +0.0010].
"""
from __future__ import annotations

from src.rating.dp_table import MapTable
from src.rating.engine import Engine, Team

MAP_PICK_BONUS = 0.03


def map_theo(eng: Engine, table: MapTable, a: Team, b: Team, map_name: str, t: float, season: int,
             pick: int = 0) -> float:
    """P(A wins this map). pick: +1 A picked it, -1 B picked it, 0 decider / unknown."""
    d, dv, dl, _ = eng.predict_map(a, b, map_name, t, season)
    return table.map_p(d + MAP_PICK_BONUS * pick, dv, dl)


def series_theo_given_maps(eng: Engine, table: MapTable, a: Team, b: Team, maps: list[str], t: float,
                           season: int, best_of: int) -> float:
    """P(A wins the series) once the maps are known (no pick bonus)."""
    ps = [map_theo(eng, table, a, b, m, t, season) for m in maps]
    need = best_of // 2 + 1

    def rec(i: int, wa: int, wb: int) -> float:
        if wa == need:
            return 1.0
        if wb == need or i >= len(ps):
            return 0.0
        return ps[i] * rec(i + 1, wa + 1, wb) + (1 - ps[i]) * rec(i + 1, wa, wb + 1)

    return rec(0, 0, 0)
