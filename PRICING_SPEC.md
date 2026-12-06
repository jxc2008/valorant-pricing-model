# PRICING_SPEC — pre-match theo v3 (draft for approval)

Status: **draft, nothing built.** This is research code only. It does not touch `src/quoting/`, `src/main.py` or `scripts/shadow_quotes.py`.
Source: interview of 2026-12-06. Every item below records your answer or marks where I chose a default (**[default]**).

## 1. Output

For a match A vs B (BO3 or BO5) the model returns:
- P(A wins series), with a model sd;
- P(A wins map) for each map in the pool, with sd;
- the predicted veto distribution.

The theo is the model alone, with no market input. Pinnacle and Kalshi are used only to evaluate it and, later, in the strategy layer.

## 2. Model

**Round model.** For team A on side s (atk = +1, def = −1) on map m:

```
logit P(A wins round) = S_A − S_B + γ_A,m − γ_B,m + s·δ_m  [+ π·pick_A,m  if §4 test passes]
S_X = mean(θ_p over X's five) + c_X + ρ_region(X)
```

| Term | Meaning | Prior / dynamics |
|---|---|---|
| θ_p | player strength | New player: tier-2 prior if one exists, otherwise w·mean of known teammates. Variance grows q_player per day. |
| c_X | team offset (chemistry/system) | **Players + team blend.** Variance inflated in proportion to roster churn (the share of the five that changed), so a 2-player swap partly resets it. |
| ρ_r | region offset | Identified by international maps. |
| γ_X,m | team × map specialisation | Strongly shrunk toward 0. |
| δ_m | league attack advantage on map m | |

This extends engine (b) (`src/rating/engine.py`) with c_X, the churn-scaled reset, economy, patches and the veto.

**Opponent adjustment comes from the structure.** Each map's rounds update every state relative to what was expected given the opponent's strength, so rounds won against a strong team move a rating more.

**Economy-aware likelihood (pending the pilot, §5).** Each round is classified as pistol, gun vs gun, or eco / anti-eco from both teams' buy states.
- Strength enters gun and pistol rounds at full weight.
- Eco rounds enter at a fitted weight w_eco ≤ 1, around the fixed buy-state baseline (gun side 0.822).
- Rounds within a map stay down-weighted by κ, because they aren't independent.

**Player stats steer the split within a team (option 1, approved).** Team round results still decide how much the team's total strength moves after a map. Each player's share of that move is tilted by their per-map stats, adjusted for the opponent and the agent role.
- The tilt uses vlr Rating 2.0, KAST, and first kills minus first deaths.
- It does not stack kills, ACS and ADR. Damage is mostly explained by kills (about 80%), so using them together counts kills twice.
- The sum of the five players' moves is unchanged, so the stats only decide who gets the credit.
- The tilt strength τ is fitted.

**Pistol skill [candidate].** A team-level pistol offset, used on rounds 1 and 13 only. It is kept only if it improves validation log loss.

**Time and patches** (as you chose: decay only, no separate form term):
- Recency: variance grows each day (q_*) and at the season boundary. The rates are fit, not assumed.
- Major patch dates: every rating's variance gets inflated (v_patch).
- A reworked or returning map resets its γ_·,m and δ_m to the prior.
- Rounds from older patches are down-weighted by λ_patch^(patches since).

**Map → series:**
- The production round-by-round dynamic program turns round probabilities into P(map), averaged over starting side (`src/rating/dp_table.py`). Its pistol, anti-eco and overtime handling is unchanged.
- **Veto model:** a sequential choice model over the pick/ban order. Each team's ban and pick propensities per map come from its own history (shrunk to the league) plus its relative map strength. The output is P(map 1, map 2, decider) for BO3 and the equivalent for BO5.
- Series P = Σ over veto outcomes of P(veto) × the series composition of the map probabilities. Maps are **independent given the maps and the strengths**, plus the pick effect if §4 keeps it.

**Uncertainty.** The sd comes from Monte Carlo over the rating posteriors (Gaussian marginals), lineup uncertainty (§3) and the veto distribution.

## 3. Lineups

- Default: the team's most recent five on vlr; announced changes are used when vlr lists them.
- Override: `data/lineup_overrides.json` (match → five, set by you) always wins.
- An unconfirmed lineup adds variance.

## 4. Map-pick advantage test (before modelling it)

1. For every 2023–25 map with a known picker (4,037 of 4,938 maps have `picked_by_id`), compute the model's P(picker wins) **without** a pick term, using ratings from before that match.
2. Compare the actual picker win rate with that expectation. Report the excess overall and by strength-gap bucket (|S_A − S_B| terciles), with an event-clustered CI.
3. Add a global bonus π only if the excess CI excludes 0. Per-team "good/bad picker" effects are deferred (you called them an edge case).

The test uses pre-match ratings, so the strength gap is controlled: teams pick maps they are already strong on, and γ should absorb part of that.

## 5. Data

| Item | Have | Need |
|---|---|---|
| Tier-1 matches 2023–26 | 1,951 (333 / 436 / 532 / 650) | — |
| Per-round winner and side | 104,737 rounds | — |
| Veto text | 1,942 matches | Parser for the pick/ban sequence |
| Lineups | 9,870 map-team rows | — |
| Per-player per-map stats | 49,368 rows, all 4,938 maps (rating2, ACS, KAST, ADR, FK, FD, agent) | — |
| Event stats pages (vlr, sortable) | — | **Not for the tilt:** event totals include matches after the one being priced, which would leak future data. They may be useful for tier-2 newcomer priors (1 page per event, ask first). |
| Buy state per round | only `match_round_data` (712 rounds, ~30 maps): too few | **Pilot: vlr economy tab, ~200 most recent matches (approved).** Measure the out-of-sample log-loss gain from economy weighting on those, then ask before scraping the remaining ~1,750. |
| Patch dates / map reworks | none | A hand-entered `data/patches.json` (date, major y/n, maps changed) |
| Tier-2 | 136–166 player priors | See §6 |

## 6. Evaluation

- **Primary: outcome log loss** (series and map), out of sample. **Secondary:** Brier, a reliability table, and the distance to the de-vigged Pinnacle close (Shin). 95% CIs from an event-clustered bootstrap; n stated for every number.
- **Splits:** fit states walk-forward. Tune hyperparameters on 2023–24 → predict 2025. Report 2026 once per model version.
  - 2026 has already been looked at in earlier rounds (v2, (b), ablation), so it is not a clean holdout.
  - The clean test is 2027 forward, via shadow quoting once you approve that.
- **Baselines:** v2 (current shadow), (b), the Pinnacle close (where it exists, 579 matches in 2026).
- **Ablation ladder:** add one component at a time (c_X/churn → stats tilt τ → pistol offset → economy → patches → veto → π). Keep a component only if 2025 validation log loss improves. Report each step on 2026.
- **Tier 2, re-tested on outcomes [default].** The round-4 result (tier-2 worsened the fit to the close, +0.89 pts) was scored against the close, not results. Add the tier-2 maps with the tier offset and keep them only if validation outcome log loss improves.

### How much to trust the Pinnacle close (2026, cached, `thunderedge/research/pin_efficiency.py`)

n = 579 matches, 16 events. Coin flip log loss = 0.693.

| De-vig | Log loss | Brier | Calibration slope b | Intercept a |
|---|---|---|---|---|
| mult | 0.644 [0.623, 0.661] | 0.227 [0.217, 0.235] | 0.96 [0.81, 1.18] | −0.13 [−0.27, +0.02] |
| power | 0.645 [0.621, 0.664] | 0.227 [0.217, 0.236] | 0.86 [0.72, 1.05] | −0.13 [−0.27, +0.02] |
| Shin | 0.644 [0.622, 0.663] | 0.227 [0.217, 0.235] | 0.89 [0.75, 1.10] | −0.13 [−0.27, +0.02] |

- The close is calibrated within noise: b's CI includes 1 under every method. The point estimates lean slightly over-confident (b < 1), but with only 16 events the CIs are wide.
- Calibration is not efficiency: a calibrated price can still miss information.
- For comparison, earlier work found (b) indistinguishable from the Thunderpick close on outcomes: 0.666 vs 0.670 on n=94 clean rows (REPORT_v2 D.3).
- So "close = truth" is a usable secondary target, and that is why outcomes are primary.

## 7. Build order

1. Veto parser, plus the §4 pick test (no new data).
2. Engine v3 core: c_X with churn, patches, the veto model, MC sd. Ablation on the current data.
3. Economy pilot scrape (~200 pages), the economy likelihood, ablation on the pilot subset.
4. Tier-2 outcome re-test.
5. Report (REPORT_pricing_v1.md): tables first, verdicts, decisions.

## 8. Open choices [defaults I'll use unless you say otherwise]

- **Patch list:** I compile `data/patches.json` from public patch notes, and you review it.
- **BO5:** the same machinery with a 7-map veto sequence.
- **Draws/forfeits:** excluded.
- **Overtime:** handled by the existing dynamic program; ratings learn from regulation rounds only (rounds 1–24), per CLAUDE.md.

## 9. Results log (2026-12-06; all tuned on 2024-25 only, 2026 reported once)

| Component | 2024-25 | 2026 (vs v3) | Status |
|---|---|---|---|
| Stats tilt (rate 0.05, scale 1) | map LL 0.67275 -> 0.67190 | series -0.0042 [-0.0105, +0.0025] vs (b) | **on (v3)** |
| Team offset with churn reset | worse at every setting | - | off |
| Newcomer prior / season shrink / early boost | fail keep rule | within +/-0.0004 | off |
| Rebuild penalty (0.1, 60 d) | passes keep rule | series +0.0010 [-0.0047, +0.0072] | off (no 2026 gain) |
| Team attack/defence lean | worse at every setting | - | off |
| Map-pick bonus 0.03 | pick excess +2.5 pts [+0.7, +4.3], n=2,001 | map LL -0.0010 [-0.0031, +0.0010] | **on for per-map quotes only** (`src/rating/prematch.py`) |
| Veto model (`src/rating/veto.py`) | ban/pick choice LL beats uniform and history-only | series vs pool mean -0.0001 [-0.0003, 0.0000]; map-position markets -0.0010 [-0.0033, +0.0014] | **use for map-position quotes**; series unaffected |
| Tier-2 maps (VCL 2025-26) | 2025 map LL -0.0001 | series +0.0021 [-0.0124, +0.0152] | off |
| Economy filtering (pilot, 200 matches) | dropping eco rounds or keeping only same-buy rounds worsens predictions | - | off; remaining ~1,750 pages not needed |
